import json
import sqlite3
from pathlib import Path

import pytest

from qms_common.database import (
    DatabaseError,
    DatabaseRegistry,
    begin_write,
    configure_database,
    connect_existing,
    create_database_file,
    create_recovery_snapshot,
    database_signature,
    has_suite_schema,
    initialize_database,
    open_connection,
    record_schema_version,
    reset_schema_cache,
    run_script,
    schema_setup,
    table_columns,
    table_exists,
    table_names,
)


def test_introspection_helpers_describe_tables_and_columns(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as connection:
        connection.execute('CREATE TABLE widgets (id TEXT PRIMARY KEY, "odd ""name""" TEXT)')
        connection.execute("CREATE TABLE counters (id INTEGER PRIMARY KEY AUTOINCREMENT)")
        connection.execute("INSERT INTO counters DEFAULT VALUES")  # creates sqlite_sequence
        assert table_exists(connection, "widgets")
        assert not table_exists(connection, "missing")
        names = table_names(connection)
        assert {"widgets", "counters", "suite_metadata"} <= names
        assert not any(name.startswith("sqlite_") for name in names)  # engine-internal hidden
        assert table_columns(connection, "widgets") == {"id", 'odd "name"'}
        assert table_columns(connection, "missing") == set()


def test_begin_write_takes_the_write_lock_immediately(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as first:
        first.commit()
        begin_write(first)
        other = sqlite3.connect(path, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()


def test_create_database_and_open_connection_enable_foreign_keys(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    configure_database(path)
    try:
        with open_connection() as connection:
            assert has_suite_schema(connection)
            assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        configure_database(None)


def test_create_database_does_not_replace_file_created_at_same_time(tmp_path, monkeypatch):
    path = (tmp_path / "workspace.sqlite3").resolve()
    original_open = Path.open

    def competing_create(self, mode="r", *args, **kwargs):
        if self == path and mode == "xb":
            with original_open(self, "wb") as existing:
                existing.write(b"other workspace")
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", competing_create)
    with pytest.raises(FileExistsError, match="already exists"):
        create_database_file(path)
    assert path.read_bytes() == b"other workspace"


def test_database_registry_remembers_and_forgets_selected_database(tmp_path):
    registry = DatabaseRegistry(tmp_path / "config" / "databases.json")
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"

    registry.remember(first)
    registry.remember(second)
    assert registry.load() == {
        "default": str(second.resolve()),
        "databases": [str(second.resolve()), str(first.resolve())],
    }

    registry.forget(second)
    assert registry.load()["default"] == str(first.resolve())


def test_database_registry_tracks_workspace_ids_and_drops_forgotten_entries(tmp_path):
    registry = DatabaseRegistry(tmp_path / "config" / "databases.json")
    first = tmp_path / "first.sqlite3"
    second = tmp_path / "second.sqlite3"
    workspace_id = "949cfa76-a8f7-4e16-a4cf-29eb84f77f5f"

    registry.remember(first, workspace_id=workspace_id)
    registry.remember(second)

    assert registry.matching_workspace_ids(second, workspace_id) == [str(first.resolve())]
    registry.forget(first)
    assert registry.load().get("workspace_ids") is None


def test_database_registry_rejects_malformed_workspace_id(tmp_path):
    settings = tmp_path / "databases.json"
    settings.write_text(
        '{"default": null, "databases": [], "workspace_ids": {"copy.sqlite3": "not-a-uuid"}}',
        encoding="utf-8",
    )
    with pytest.raises(DatabaseError, match="invalid identity"):
        DatabaseRegistry(settings).load()


def test_database_registry_tolerates_a_utf8_bom(tmp_path):
    # External editors (e.g. Windows PowerShell Set-Content -Encoding utf8) write a BOM.
    settings = tmp_path / "databases.json"
    settings.write_bytes(b'\xef\xbb\xbf{"default": null, "databases": []}')
    assert DatabaseRegistry(settings).load() == {"default": None, "databases": []}


def test_existing_sqlite_can_be_initialized_without_removing_other_tables(tmp_path):
    path = tmp_path / "metrology.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE inspection_tools (id TEXT PRIMARY KEY)")
    connection.commit()

    initialize_database(connection)

    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inspection_tools'"
    ).fetchone()
    assert has_suite_schema(connection)
    connection.close()


def test_recovery_snapshot_includes_database_and_readable_module_exports(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    configure_database(path)
    try:
        with open_connection() as connection:
            connection.execute("CREATE TABLE part_builds (id TEXT PRIMARY KEY, part_number TEXT)")
            connection.execute("INSERT INTO part_builds VALUES ('part-1', 'ABC-123')")

        snapshot = create_recovery_snapshot()

        assert (snapshot / path.name).is_file()
        export = json.loads((snapshot / "part_builder.json").read_text(encoding="utf-8"))
        assert export["tables"]["part_builds"][0]["part_number"] == "ABC-123"
        backup = sqlite3.connect(snapshot / path.name)
        try:
            assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert backup.execute("SELECT part_number FROM part_builds").fetchone()[0] == "ABC-123"
        finally:
            backup.close()
    finally:
        configure_database(None)


def test_open_connection_surfaces_missing_database(tmp_path):
    with pytest.raises(DatabaseError, match="does not exist"):
        with open_connection(tmp_path / "missing.sqlite3"):
            pass

def _change_counter(path):
    with open(path, "rb") as handle:
        handle.seek(24)
        return int.from_bytes(handle.read(4), "big")


def test_initialize_database_does_not_write_once_set_up(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    before = _change_counter(path)
    reset_schema_cache()
    with open_connection(path) as connection:
        initialize_database(connection)
    assert _change_counter(path) == before


def test_workspace_identity_is_created_for_existing_schema_and_remains_stable(tmp_path):
    from qms_common.database import ensure_workspace_id

    path = create_database_file(tmp_path / "workspace.sqlite3")
    with open_connection(path) as connection:
        original = ensure_workspace_id(connection)
        connection.execute("DELETE FROM suite_metadata WHERE key='workspace_id'")
        initialize_database(connection)
        migrated = ensure_workspace_id(connection)
        initialize_database(connection)
        assert migrated != original
        assert ensure_workspace_id(connection) == migrated


def test_schema_setup_runs_once_until_the_schema_changes(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    calls = []

    @schema_setup
    def ensure(connection):
        calls.append(1)
        connection.execute("CREATE TABLE IF NOT EXISTS widgets (id INTEGER PRIMARY KEY)")

    for _ in range(3):
        with open_connection(path) as connection:
            ensure(connection)
    assert len(calls) == 1
    with open_connection(path) as connection:
        connection.execute("CREATE TABLE other (id INTEGER)")
    with open_connection(path) as connection:
        ensure(connection)
    assert len(calls) == 2


def test_schema_setup_rolls_back_a_failed_migration_completely(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")

    @schema_setup
    def ensure(connection):
        run_script(connection, "CREATE TABLE half (id INTEGER); CREATE TABLE done (id INTEGER);")
        record_schema_version(connection, "half", 1)
        raise RuntimeError("migration failed")

    with pytest.raises(RuntimeError):
        with open_connection(path) as connection:
            ensure(connection)
    with open_connection(path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert not {"half", "done"} & tables
        assert connection.execute("SELECT 1 FROM schema_migrations WHERE module='half'").fetchone() is None


def test_schema_setup_joins_the_callers_transaction(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")

    @schema_setup
    def ensure(connection):
        connection.execute("CREATE TABLE IF NOT EXISTS joined (id INTEGER)")

    with open_connection(path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ensure(connection)
        assert connection.in_transaction
        connection.rollback()
        assert connection.execute("SELECT 1 FROM sqlite_master WHERE name='joined'").fetchone() is None


def test_run_script_keeps_the_transaction_open_and_handles_triggers(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as connection:
        connection.execute("BEGIN")
        run_script(
            connection,
            """
            -- comment; with a semicolon
            CREATE TABLE a (id INTEGER, note TEXT DEFAULT 'x;y');
            CREATE TABLE log (id INTEGER);
            CREATE TRIGGER a_log AFTER INSERT ON a BEGIN
                INSERT INTO log VALUES (NEW.id);
                INSERT INTO log VALUES (NEW.id + 1);
            END;
            """,
        )
        assert connection.in_transaction
        connection.execute("INSERT INTO a (id) VALUES (1)")
        assert [row[0] for row in connection.execute("SELECT id FROM log ORDER BY id")] == [1, 2]
        assert connection.execute("SELECT note FROM a").fetchone()[0] == "x;y"


def test_record_schema_version_writes_only_when_the_version_changes(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as connection:
        record_schema_version(connection, "widgets", 1)
    before = _change_counter(path)
    with open_connection(path) as connection:
        record_schema_version(connection, "widgets", 1)
    assert _change_counter(path) == before
    with open_connection(path) as connection:
        record_schema_version(connection, "widgets", 2)
        assert connection.execute("SELECT version FROM schema_migrations WHERE module='widgets'").fetchone()[0] == 2


def test_record_schema_version_refuses_to_lower_a_newer_version(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as connection:
        record_schema_version(connection, "widgets", 3)
        with pytest.raises(DatabaseError, match="upgraded by a newer version of Open ERP"):
            record_schema_version(connection, "widgets", 2)
        assert connection.execute("SELECT version FROM schema_migrations WHERE module='widgets'").fetchone()[0] == 3


@pytest.mark.parametrize("name", ["plain.sqlite3", "with space #1.sqlite3", "100% done.sqlite3"])
def test_connect_existing_opens_awkward_paths_but_never_creates_a_file(tmp_path, name):
    path = create_database_file(tmp_path / name)
    connection = connect_existing(path)
    try:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    missing = tmp_path / "gone" / name
    with pytest.raises(DatabaseError, match="does not exist"):
        connect_existing(missing)
    assert not missing.exists()


def test_commit_hook_runs_inside_each_sqlite_transaction_that_changed_rows(tmp_path, commit_hook):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as connection:
        connection.execute("CREATE TABLE widgets (id INTEGER)")
        connection.execute("CREATE TABLE audit (widgets INTEGER)")
    commit_hook(lambda hooked: hooked.execute("INSERT INTO audit SELECT COUNT(*) FROM widgets"))

    with open_connection(path) as connection:
        connection.execute("SELECT COUNT(*) FROM widgets").fetchone()
        connection.commit()
        connection.execute("INSERT INTO widgets VALUES (1)")
        connection.commit()
        connection.commit()
        connection.execute("INSERT INTO widgets VALUES (2)")
        connection.rollback()
        connection.commit()
        with connection:
            connection.execute("INSERT INTO widgets VALUES (3)")
        connection.execute("INSERT INTO widgets VALUES (4)")

    commit_hook(None)
    with open_connection(path) as connection:
        # One record per saved transaction, written before it committed, so it saw that transaction's rows.
        assert [row[0] for row in connection.execute("SELECT widgets FROM audit")] == [1, 2, 3]


def test_a_failing_commit_hook_keeps_the_sqlite_change_from_saving(tmp_path, commit_hook):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    with open_connection(path) as connection:
        connection.execute("CREATE TABLE widgets (id INTEGER)")

    def refuse(_connection):
        raise PermissionError("audit unavailable")

    commit_hook(refuse)
    with pytest.raises(PermissionError, match="audit unavailable"):
        with open_connection(path) as connection:
            connection.execute("INSERT INTO widgets VALUES (1)")
    connection = connect_existing(path)
    try:
        with pytest.raises(PermissionError, match="audit unavailable"):
            with connection:
                connection.execute("INSERT INTO widgets VALUES (2)")
        assert not connection.in_transaction
    finally:
        connection.close()

    commit_hook(None)
    with open_connection(path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM widgets").fetchone()[0] == 0


def test_database_signature_changes_only_when_a_write_commits(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    before = database_signature(path)
    assert before is not None
    with open_connection(path) as connection:
        connection.execute("SELECT count(*) FROM sqlite_master").fetchall()
    assert database_signature(path) == before
    with sqlite3.connect(path) as other:
        other.execute("CREATE TABLE example (value)")
    assert database_signature(path) != before
    (tmp_path / "open_erp.sqlite3-wal").write_bytes(b"")
    assert database_signature(path) is None
    assert database_signature(tmp_path / "missing.sqlite3") is None
