import sqlite3

import pytest

from qms_common import document_store, sync_guard, workspace_move
from qms_common.database import (
    RETIRED_SUFFIX, RetiredWorkspace, create_database_file, initialize_database, open_connection, retirement_marker,
)
from qms_common.database_adapter import PostgreSQLConnection
from qms_common.inflation import ensure_schema as cpi_schema
from qms_common.record_folders import ensure_schema as folders_schema
from qms_common.workspace_move import (
    MoveRefused,
    check_target_is_fresh,
    copy_order,
    move_workspace,
    parents_first,
    retire_workspace,
    seeded_tables,
)

STEPS = [initialize_database, cpi_schema, folders_schema]


class UntouchedTarget(PostgreSQLConnection):
    def __init__(self) -> None:
        pass

    def __getattribute__(self, name):
        if name in {"execute", "executemany", "commit", "rollback"}:
            raise AssertionError("a refused source must not touch the PostgreSQL database")
        return super().__getattribute__(name)


def _set_up(path):
    create_database_file(path)
    with open_connection(path) as connection:
        for step in STEPS:
            step(connection)
    return path


def test_tables_are_copied_after_the_tables_they_link_to():
    links = [("lines", "orders"), ("orders", "customers"), ("lines", "parts"), ("accounts", "accounts")]

    order = copy_order(["lines", "orders", "customers", "parts", "accounts"], links)

    assert order.index("customers") < order.index("orders") < order.index("lines")
    assert order.index("parts") < order.index("lines")
    with pytest.raises(MoveRefused, match="loop: a, b"):
        copy_order(["a", "b", "c"], [("a", "b"), ("b", "a")])


def test_rows_of_a_self_linking_table_come_after_the_row_they_point_to():
    columns = ["id", "parent_id", "name"]
    rows = [(3, 2, "grandchild"), (4, None, "loose"), (2, 1, "child"), (5, 99, "missing parent"), (1, None, "root")]

    ordered = parents_first(rows, columns, [(["parent_id"], ["id"])])

    ids = [row[0] for row in ordered]
    assert sorted(ids) == [1, 2, 3, 4, 5]
    assert ids.index(1) < ids.index(2) < ids.index(3)


@pytest.mark.parametrize("problem", ["not open erp", "older copy", "open elsewhere"])
def test_a_source_that_cannot_be_moved_is_refused_before_postgresql_is_touched(tmp_path, monkeypatch, problem):
    source = tmp_path / "Shop.sqlite3"
    if problem == "not open erp":
        sqlite3.connect(source).close()
        expected = "not an Open ERP database"
    else:
        create_database_file(source)
        if problem == "older copy":
            sync_guard.stamp_path(source).write_text(
                sync_guard.SaveStamp(3, "2026-12-14T15:00:00+00:00", "OFFICE-PC").to_json(), encoding="utf-8"
            )
            expected = "older than work saved on OFFICE-PC"
        else:
            monkeypatch.setattr(sync_guard, "machine_name", lambda: "OFFICE-PC")
            sync_guard.begin_session(source)
            monkeypatch.setattr(sync_guard, "machine_name", lambda: "SERVER")
            expected = "open in Open ERP on OFFICE-PC"

    try:
        with pytest.raises(MoveRefused, match=expected):
            move_workspace(source, UntouchedTarget(), STEPS, commit=True)
    finally:
        sync_guard.end_session()


def test_only_an_empty_database_or_a_new_open_erp_setup_counts_as_fresh(tmp_path):
    seeded = seeded_tables(tmp_path / "new.sqlite3", STEPS)
    assert "cpi_annual" in seeded and "record_folders" not in seeded

    empty = tmp_path / "empty.sqlite3"
    sqlite3.connect(empty).close()
    target = _set_up(tmp_path / "server.sqlite3")
    with open_connection(empty) as connection:
        check_target_is_fresh(connection, seeded)
    with open_connection(target) as connection:
        check_target_is_fresh(connection, seeded)
        connection.execute(
            "INSERT INTO record_folders (record_type, record_id, folder_path, updated_at) VALUES (?, ?, ?, ?)",
            ("job", "J-1", "Jobs/J-1", "2026-12-24T09:00:00+00:00"),
        )
        with pytest.raises(MoveRefused, match=r"record_folders \(1 row\)"):
            check_target_is_fresh(connection, seeded)
    with open_connection(empty) as connection:
        connection.execute("CREATE TABLE invoices (id INTEGER)")
        with pytest.raises(MoveRefused, match="1 table that Open ERP did not create"):
            check_target_is_fresh(connection, seeded)


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    root = tmp_path / "Drive" / "ERP"
    source = _set_up(root / "000 DATABASE" / "Shop.sqlite3")
    document_store.setup_document_root(root, database_path=source)
    return source, root, document_store.file_sha256(source)


def test_retirement_preserves_original_bytes_and_refuses_a_late_sync_of_either_file(desktop, tmp_path):
    source, root, digest = desktop
    old_marker = root / document_store.ROOT_MARKER_NAME
    original = old_marker.read_bytes()
    setting = document_store.load_root_setting(source)
    drawing = root / "drawing.pdf"
    drawing.write_bytes(b"keep")
    server = document_store.create_document_root(tmp_path / "server" / "ERP", setting.root_id)
    archive = retire_workspace(source, root, moved_sha256=digest)

    assert not source.exists() and document_store.file_sha256(archive) == digest
    assert not old_marker.exists() and (root / document_store.RETIRED_ROOT_MARKER).read_bytes() == original
    assert drawing.read_bytes() == b"keep"
    assert document_store.is_document_root(server, setting.root_id)
    assert document_store.is_system_file(archive.name)
    assert document_store.is_system_file(retirement_marker(source).name)
    with pytest.raises(RetiredWorkspace, match="Private Server"):
        create_database_file(source)
    assert not source.exists()
    with pytest.raises(document_store.DocumentRootUnavailable, match="retired"):
        document_store.locate_document_root(setting.root_id, root.name, drives=[])

    source.write_bytes(archive.read_bytes())
    old_marker.write_bytes(original)
    for path in (source, archive):
        with pytest.raises(RetiredWorkspace, match="Private Server"), open_connection(path):
            pytest.fail("Opened retired database")
    assert document_store.read_root_marker(root) is None
    with pytest.raises(document_store.DocumentRootUnavailable, match="retired"):
        document_store.create_document_root(root, setting.root_id)
    with pytest.raises(document_store.DocumentRootUnavailable, match="retired"):
        document_store.locate_root_manually(root, database_path=source, mark_if_unmarked=True)
    assert document_store.locate_document_root(setting.root_id, root.name, drives=[server.parent]) == server


def test_move_cannot_issue_a_fingerprint_for_a_changing_source(desktop, monkeypatch):
    source, _root, _digest = desktop
    copy = workspace_move._private_copy

    def copy_then_edit(original, destination):
        copy(original, destination)
        with open_connection(original) as connection:
            connection.execute("CREATE TABLE later_work (value TEXT)")

    monkeypatch.setattr(workspace_move, "_private_copy", copy_then_edit)
    with pytest.raises(MoveRefused, match="changed while it was being copied"):
        move_workspace(source, UntouchedTarget(), STEPS, commit=True)


@pytest.mark.parametrize("problem", ["edited", "stale", "in-use", "journal", "other root", "archive exists"])
def test_retirement_refusals_leave_both_originals_intact(desktop, tmp_path, problem):
    source, root, digest = desktop
    requested = root
    archive = source.with_name(source.name + RETIRED_SUFFIX)
    if problem == "edited":
        with open_connection(source) as connection:
            connection.execute("CREATE TABLE later_work (value TEXT)")
        reason = "does not match the completed move"
    elif problem == "stale":
        sync_guard.stamp_path(source).write_text(sync_guard.SaveStamp(5, "2026-12-29", "PC").to_json())
        reason = "older than work"
    elif problem == "in-use":
        sync_guard.in_use_path(source).write_text("{}")
        reason = "open-erp-in-use"
    elif problem == "journal":
        source.with_name(source.name + "-journal").touch()
        reason = "journal"
    elif problem == "other root":
        requested = document_store.create_document_root(tmp_path / "server", document_store.read_root_marker(root).root_id)
        reason = "containing the desktop database"
    else:
        archive.write_bytes(b"existing backup")
        reason = "already exists"
    before = source.read_bytes()
    with pytest.raises(MoveRefused, match=reason):
        retire_workspace(source, requested, moved_sha256=digest)
    assert source.read_bytes() == before and not retirement_marker(source).exists()
    assert document_store.read_root_marker(root) is not None and document_store.read_root_marker(requested) is not None
    if problem == "archive exists":
        assert archive.read_bytes() == b"existing backup"
    else:
        assert not archive.exists()


def test_failed_retirement_restores_database_if_document_marker_is_locked(desktop, monkeypatch):
    source, root, digest = desktop

    def locked_marker(old, new):
        if old.name == document_store.ROOT_MARKER_NAME:
            raise PermissionError("marker locked")
        document_store.rename_no_overwrite(old, new)

    monkeypatch.setattr(workspace_move, "rename_no_overwrite", locked_marker)
    with pytest.raises(PermissionError, match="marker locked"):
        retire_workspace(source, root, moved_sha256=digest)
    assert document_store.file_sha256(source) == digest and not retirement_marker(source).exists()
    assert document_store.current_document_root(database_path=source, drives=[]) == root


def test_retirement_never_overwrites_a_file_returned_by_sync_during_rollback(desktop, monkeypatch):
    source, root, digest = desktop

    def synced_back(old, new):
        document_store.rename_no_overwrite(old, new)
        if old == source:
            source.write_bytes(b"another PC's copy")

    monkeypatch.setattr(workspace_move, "rename_no_overwrite", synced_back)
    with pytest.raises(MoveRefused, match="remains blocked"):
        retire_workspace(source, root, moved_sha256=digest)
    assert source.read_bytes() == b"another PC's copy"
    assert document_store.file_sha256(source.with_name(source.name + RETIRED_SUFFIX)) == digest
    assert retirement_marker(source).is_file()
    assert document_store.read_root_marker(root) is not None
