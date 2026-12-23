import json
import sqlite3
from types import SimpleNamespace

import keyring
import pytest

from qms_common.database_adapter import (
    HybridRow,
    PostgreSQLConnection,
    connect_postgresql,
    hybrid_row_factory,
    qmark_to_pyformat,
    sqlite_error,
)
from qms_common.database_targets import (
    CredentialStoreError,
    PostgreSQLCredentialStore,
    PostgreSQLTarget,
)
from qms_common import database


def test_qmark_adapter_ignores_literals_comments_and_postgresql_dollar_quotes():
    sql = """SELECT ?, '?', "?", $$ ? $$, $body$ ? $body$ -- ?
              /* ? */ WHERE value = ?"""

    assert qmark_to_pyformat(sql) == """SELECT %s, '?', "?", $$ ? $$, $body$ ? $body$ -- ?
              /* ? */ WHERE value = %s"""


def test_qmark_adapter_does_not_change_postgresql_json_operators():
    assert qmark_to_pyformat("SELECT payload ?| array['a', 'b'] WHERE id = ?") == (
        "SELECT payload ?| array['a', 'b'] WHERE id = %s"
    )


def test_qmark_adapter_escapes_percent_literals_for_psycopg():
    assert qmark_to_pyformat("SELECT strftime('%Y-%m-%d', ?), '100%'") == (
        "SELECT strftime('%%Y-%%m-%%d', %s), '100%%'"
    )


def test_postgresql_table_ddl_widens_real_columns_only():
    class DriverConnection:
        def __init__(self):
            self.statements = []

        def execute(self, statement, _parameters):
            self.statements.append(statement)
            return SimpleNamespace(statusmessage="CREATE TABLE", rowcount=-1)

    driver = DriverConnection()
    connection = PostgreSQLConnection(driver)

    connection.execute(
        "\n  -- price history\n  CREATE TABLE prices (price_each REAL, realm TEXT DEFAULT 'REAL', note TEXT) -- REAL"
    )
    connection.execute("ALTER TABLE prices ADD COLUMN rate real NOT NULL DEFAULT 0")
    connection.execute("SELECT 'REAL', price_each FROM prices WHERE realm = ?", ("REAL",))

    assert driver.statements == [
        "\n  -- price history\n  CREATE TABLE prices (price_each DOUBLE PRECISION, realm TEXT DEFAULT 'REAL', "
        "note TEXT) -- REAL",
        "ALTER TABLE prices ADD COLUMN rate DOUBLE PRECISION NOT NULL DEFAULT 0",
        "SELECT 'REAL', price_each FROM prices WHERE realm = %s",
    ]


def test_postgresql_setup_widens_existing_real_columns_from_their_text_value():
    class DriverConnection:
        def __init__(self):
            self.statements = []

        def execute(self, statement, _parameters=()):
            self.statements.append(statement)
            rows = [("invoice_line_items", "price_each")] if "data_type = 'real'" in statement else []
            return SimpleNamespace(statusmessage="SELECT", rowcount=-1, fetchall=lambda: rows)

    driver = DriverConnection()

    database._widen_postgresql_real_columns(PostgreSQLConnection(driver))

    assert driver.statements[-1] == (
        'ALTER TABLE "invoice_line_items" ALTER COLUMN "price_each" '
        'TYPE DOUBLE PRECISION USING "price_each"::text::double precision'
    )


def test_hybrid_row_supports_sqlite_access_and_mapping_conversion():
    row = HybridRow(("id", "name"), (4, "Example"))

    assert row[0] == 4
    assert row["name"] == "Example"
    assert dict(row) == {"id": 4, "name": "Example"}
    identifier, name = row
    assert (identifier, name) == tuple(row) == (4, "Example")
    assert row.keys() == ["id", "name"]
    assert {**row} == {"id": 4, "name": "Example"}


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [
        ("23505", sqlite3.IntegrityError),
        ("23503", sqlite3.IntegrityError),
        ("22003", sqlite3.DataError),
        ("40001", sqlite3.OperationalError),
        ("08006", sqlite3.OperationalError),
        ("42601", sqlite3.DatabaseError),
    ],
)
def test_postgresql_errors_map_to_existing_sqlite_error_contract(sqlstate, expected):
    class DriverError(Exception):
        pass

    error = DriverError("database failure")
    error.sqlstate = sqlstate

    mapped = sqlite_error(error)

    assert isinstance(mapped, expected)
    assert str(mapped) == "database failure"


def test_postgresql_target_registry_data_does_not_contain_password():
    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")
    stored = target.to_dict()

    assert stored["credential_id"] == target.id
    assert "password" not in stored
    assert "secret" not in json.dumps(stored).lower()
    assert PostgreSQLTarget.from_dict(stored) == target


def test_postgresql_target_rejects_invalid_port_and_ssl_mode():
    with pytest.raises(ValueError, match="port"):
        PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app", port=70000)
    with pytest.raises(ValueError, match="SSL"):
        PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app", sslmode="unknown")


def test_peer_target_requires_the_local_socket_and_older_entries_stay_password():
    with pytest.raises(ValueError, match="local socket"):
        PostgreSQLTarget("db.example.test", "open_erp", "openerp", authentication="peer")
    with pytest.raises(ValueError, match="cannot use SSL"):
        PostgreSQLTarget("/var/run/postgresql", "open_erp", "openerp", sslmode="require", authentication="peer")
    with pytest.raises(ValueError, match="password or peer"):
        PostgreSQLTarget("db.example.test", "open_erp", "openerp", authentication="trust")
    older_entry = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app").to_dict()
    del older_entry["authentication"]
    assert PostgreSQLTarget.from_dict(older_entry).uses_password


def test_peer_target_connects_and_is_forgotten_without_the_credential_vault(monkeypatch, tmp_path):
    import psycopg

    def vault(*_args):
        pytest.fail("Peer connections must not use the credential vault")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, vault)
    target = PostgreSQLTarget("/var/run/postgresql", "open_erp", "openerp", authentication="peer")
    registry = database.DatabaseRegistry(tmp_path / "databases.json")
    registry.remember_server(target)
    monkeypatch.setattr(database, "DatabaseRegistry", lambda: registry)
    monkeypatch.setattr(database, "_database_path", None)
    monkeypatch.delenv("OPEN_ERP_DATABASE_PATH", raising=False)
    assert database.get_database_target() == target

    calls = {}

    class DriverConnection:
        autocommit = False
        info = SimpleNamespace(transaction_status=0)

    monkeypatch.setattr(psycopg, "connect", lambda **kwargs: calls.update(kwargs) or DriverConnection())
    connect_postgresql(target, None)
    assert calls["host"] == "/var/run/postgresql" and "password" not in calls

    passwords = []

    class Connection:
        def commit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        database, "connect_postgresql", lambda _target, password: passwords.append(password) or Connection(),
    )
    with database.open_connection():
        pass
    assert passwords == [None]

    registry.forget_server(target)
    assert registry.load()["servers"] == []


def test_credential_store_saves_and_loads_password_only_through_keyring(monkeypatch):
    values = {}
    monkeypatch.setattr(keyring, "set_password", lambda service, account, password:
                        values.__setitem__((service, account), password))
    monkeypatch.setattr(keyring, "get_password", lambda service, account:
                        values.get((service, account)))
    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")
    store = PostgreSQLCredentialStore()

    credential_id = store.save(target, "not-written-to-json")

    assert credential_id == target.id
    assert store.load(credential_id) == "not-written-to-json"
    assert all("not-written-to-json" not in str(key) for key in values)


def test_credential_store_surfaces_vault_failures_without_plaintext_fallback(monkeypatch):
    def fail(*_args):
        raise RuntimeError("vault unavailable")

    monkeypatch.setattr(keyring, "set_password", fail)
    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")

    with pytest.raises(CredentialStoreError, match="operating-system credential vault"):
        PostgreSQLCredentialStore().save(target, "never-persist-this")


def test_credential_store_delete_ignores_missing_entry(monkeypatch):
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda *_args: (_ for _ in ()).throw(keyring.errors.PasswordDeleteError()),
    )

    PostgreSQLCredentialStore().delete("postgresql:test")


def test_database_registry_keeps_server_settings_and_selects_the_default(monkeypatch, tmp_path):
    registry = database.DatabaseRegistry(tmp_path / "databases.json")
    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")
    monkeypatch.setattr(keyring, "set_password", lambda *_args: None)
    monkeypatch.setattr(keyring, "delete_password", lambda *_args: None)
    credential_id = PostgreSQLCredentialStore().save(target, "vault-only-password")
    assert credential_id == target.id

    registry.remember_server(target)
    registry.remember(tmp_path / "local.sqlite3")

    saved = registry.settings_path.read_text(encoding="utf-8")
    assert "vault-only-password" not in saved
    settings = registry.load()
    assert settings["default"] == str((tmp_path / "local.sqlite3").resolve())
    assert settings["servers"] == [target.to_dict()]

    registry.remember_server(target)
    settings = registry.load()
    assert settings["default"] == target.id
    assert settings["servers"] == [target.to_dict()]
    monkeypatch.setattr(database, "DatabaseRegistry", lambda: registry)
    monkeypatch.setattr(database, "_database_path", None)
    monkeypatch.delenv("OPEN_ERP_DATABASE_PATH", raising=False)
    assert database.get_database_target() == target

    registry.forget_server(target)
    assert registry.load()["default"] == str((tmp_path / "local.sqlite3").resolve())


def test_database_registry_rejects_plaintext_server_passwords(tmp_path):
    settings = tmp_path / "databases.json"
    settings.write_text(
        json.dumps(
            {
                "default": "postgresql:test",
                "databases": [],
                "servers": [
                    {
                        "host": "db.example.test",
                        "database": "open_erp",
                        "username": "open_erp_app",
                        "credential_id": "postgresql:test",
                        "password": "do-not-read",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(database.DatabaseError, match="must not be stored in JSON"):
        database.DatabaseRegistry(settings).load()


def test_postgresql_connection_uses_separate_fields_and_hybrid_rows(monkeypatch):
    import psycopg

    calls = {}

    class DriverConnection:
        autocommit = False

        class Info:
            transaction_status = 0

        info = Info()

    def connect(**kwargs):
        calls.update(kwargs)
        return DriverConnection()

    monkeypatch.setattr(psycopg, "connect", connect)
    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")

    connection = connect_postgresql(target, "vault-only-password")

    assert calls == {
        "host": "db.example.test",
        "port": 5432,
        "dbname": "open_erp",
        "user": "open_erp_app",
        "password": "vault-only-password",
        "sslmode": "prefer",
        "row_factory": hybrid_row_factory,
    }
    assert connection.in_transaction is False


def test_postgresql_connection_adapts_placeholders_and_row_access():
    class Cursor:
        rowcount = 1

        def fetchone(self):
            return HybridRow(("id", "name"), (4, "Example"))

    class DriverConnection:
        def execute(self, statement, parameters):
            self.call = (statement, parameters)
            return Cursor()

        def cursor(self):
            raise AssertionError("execute() should use the connection's execute method")

    driver = DriverConnection()
    connection = database.PostgreSQLConnection(driver)
    row = connection.execute("SELECT * FROM widgets WHERE id = ?", (4,)).fetchone()

    assert driver.call == ("SELECT * FROM widgets WHERE id = %s", (4,))
    assert row[0] == 4
    assert row["name"] == "Example"


def test_postgresql_table_metadata_uses_information_schema():
    class Cursor:
        rowcount = -1
        statusmessage = "SELECT"

        def __init__(self, rows):
            self.rows = rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

        def __iter__(self):
            return iter(self.rows)

    class DriverConnection:
        def __init__(self):
            self.results = [
                [(1,)],
                [("widgets",), ("parts",)],
                [("id",), ("part_number",)],
            ]
            self.calls = []

        def execute(self, statement, parameters):
            self.calls.append((statement, parameters))
            return Cursor(self.results.pop(0))

    driver = DriverConnection()
    connection = PostgreSQLConnection(driver)

    assert database.table_exists(connection, "widgets")
    assert database.table_names(connection) == {"widgets", "parts"}
    assert database.table_columns(connection, "widgets") == {"id", "part_number"}
    assert [call[0] for call in driver.calls] == [
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = %s",
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'",
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s",
    ]
    assert driver.calls[0][1] == ("widgets",)
    assert driver.calls[2][1] == ("widgets",)


def test_postgresql_schema_identity_uses_catalog_and_migration_versions():
    class Cursor:
        rowcount = -1
        statusmessage = "SELECT"

        def __init__(self, rows):
            self.rows = rows

        def fetchone(self):
            return self.rows[0] if self.rows else None

    class DriverConnection:
        autocommit = False

        def __init__(self):
            self.info = SimpleNamespace(transaction_status=0)
            self.calls = []

        def execute(self, statement, parameters=()):
            self.calls.append((statement, parameters))
            self.info.transaction_status = 2
            if "SELECT current_database(), current_schema()" in statement:
                rows = [("open_erp_test", "public")]
            elif "FROM information_schema.columns" in statement:
                rows = [("schema-hash",)]
            elif "FROM information_schema.tables" in statement:
                rows = [(1,)]
            elif "string_agg(module || '=' || version" in statement:
                rows = [("suite=1",)]
            else:
                raise AssertionError(f"Unexpected schema identity query: {statement}")
            return Cursor(rows)

    driver = DriverConnection()
    identity = database._schema_identity(PostgreSQLConnection(driver))

    assert identity == ("postgresql", "open_erp_test", "public", "schema-hash", "suite=1")
    assert all("PRAGMA" not in statement and "sqlite_master" not in statement
               for statement, _parameters in driver.calls)


def test_postgresql_change_counter_counts_writes_not_reads():
    class Cursor:
        def __init__(self, statusmessage, rowcount):
            self.statusmessage = statusmessage
            self.rowcount = rowcount

    class DriverConnection:
        def execute(self, statement, _parameters):
            if statement.startswith("SELECT"):
                return Cursor("SELECT 1", 1)
            return Cursor("INSERT 0 2", 2)

    connection = PostgreSQLConnection(DriverConnection())

    connection.execute("SELECT 1")
    assert connection.total_changes == 0
    connection.execute("INSERT INTO widgets VALUES (?, ?)", (1, "Example"))
    assert connection.total_changes == 2


class _TransactionDriver:
    """psycopg stand-in that records statements and how each transaction ended."""

    def __init__(self):
        self.calls = []

    def execute(self, statement, _parameters):
        self.calls.append(statement)
        status = "SELECT 1" if statement.startswith("SELECT") else "INSERT 0 1"
        return SimpleNamespace(statusmessage=status, rowcount=1)

    def commit(self):
        self.calls.append("COMMIT")

    def rollback(self):
        self.calls.append("ROLLBACK")

    def __exit__(self, exc_type, _exc_value, _traceback):
        self.calls.append("ROLLBACK" if exc_type is not None else "COMMIT")


def test_postgresql_commit_hook_runs_inside_each_transaction_that_changed_rows(commit_hook):
    driver = _TransactionDriver()
    connection = PostgreSQLConnection(driver)
    hooked = []
    commit_hook(lambda target: hooked.append(target) or target.execute("INSERT INTO audit VALUES (?)", ("x",)))

    connection.execute("SELECT 1")
    connection.commit()
    connection.execute("INSERT INTO widgets VALUES (?)", (1,))
    connection.commit()
    connection.commit()
    connection.execute("INSERT INTO widgets VALUES (?)", (2,))
    connection.rollback()
    connection.commit()
    with connection:
        connection.execute("INSERT INTO widgets VALUES (?)", (3,))

    assert hooked == [connection, connection]
    assert driver.calls == [
        "SELECT 1", "COMMIT",
        "INSERT INTO widgets VALUES (%s)", "INSERT INTO audit VALUES (%s)", "COMMIT", "COMMIT",
        "INSERT INTO widgets VALUES (%s)", "ROLLBACK", "COMMIT",
        "INSERT INTO widgets VALUES (%s)", "INSERT INTO audit VALUES (%s)", "COMMIT",
    ]


def test_a_failing_postgresql_commit_hook_rolls_the_change_back(commit_hook):
    def refuse(_connection):
        raise PermissionError("audit unavailable")

    commit_hook(refuse)
    driver = _TransactionDriver()
    connection = PostgreSQLConnection(driver)
    connection.execute("INSERT INTO widgets VALUES (?)", (1,))

    with pytest.raises(PermissionError, match="audit unavailable"):
        connection.commit()
    with pytest.raises(PermissionError, match="audit unavailable"):
        with connection:
            pass

    assert driver.calls == ["INSERT INTO widgets VALUES (%s)", "ROLLBACK"]


def test_postgresql_begin_write_takes_a_transaction_write_lock():
    class DriverConnection:
        def __init__(self):
            self.calls = []

        def execute(self, statement, _parameters):
            self.calls.append(statement)
            return SimpleNamespace(statusmessage="SELECT 1", rowcount=1)

    driver = DriverConnection()

    database.begin_write(PostgreSQLConnection(driver))

    assert driver.calls == [
        "SELECT pg_advisory_xact_lock(hashtext('open_erp.write'), "
        "hashtext(current_database() || ':' || current_schema()))"
    ]


def test_hybrid_row_factory_uses_cursor_column_names():
    class Column:
        def __init__(self, name):
            self.name = name

    class Cursor:
        description = (Column("id"), Column("label"))

    factory = hybrid_row_factory(Cursor())
    row = factory((1, "Example"))

    assert row[0] == 1
    assert row["label"] == "Example"


def test_hybrid_row_factory_accepts_statements_without_result_columns():
    class Cursor:
        description = None

    values = (1, "Example")
    assert hybrid_row_factory(Cursor())(values) is values


def test_open_connection_routes_postgresql_targets_without_a_local_file(monkeypatch):
    class FakeConnection:
        committed = False
        rolled_back = False
        closed = False

        def commit(self):
            self.committed = True

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")
    fake_connection = FakeConnection()
    monkeypatch.setattr(keyring, "get_password", lambda *_args: "vault-password")
    monkeypatch.setattr(
        database, "connect_postgresql",
        lambda received, password: fake_connection
        if received == target and password == "vault-password"
        else pytest.fail("Unexpected PostgreSQL connection arguments"),
    )
    previous_target = database._database_path

    try:
        database.configure_database(target)
        assert database.database_backend() == "postgresql"
        with database.open_connection() as connection:
            assert connection is fake_connection
        assert fake_connection.committed
        assert fake_connection.closed
        with pytest.raises(database.DatabaseError, match="no local database file path"):
            database.get_database_path()
    finally:
        database.configure_database(previous_target)


def test_open_connection_refuses_postgresql_without_vault_secret(monkeypatch):
    target = PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app")
    monkeypatch.setattr(keyring, "get_password", lambda *_args: None)
    monkeypatch.setattr(
        database, "connect_postgresql",
        lambda *_args: pytest.fail("Must not connect without a vault password"),
    )

    with pytest.raises(database.DatabaseError, match="password is not available"):
        with database.open_connection(target):
            pass
