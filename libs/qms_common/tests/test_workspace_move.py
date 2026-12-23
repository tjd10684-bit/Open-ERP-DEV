import sqlite3

import pytest

from qms_common import sync_guard
from qms_common.database import create_database_file, initialize_database, open_connection
from qms_common.database_adapter import PostgreSQLConnection
from qms_common.inflation import ensure_schema as cpi_schema
from qms_common.record_folders import ensure_schema as folders_schema
from qms_common.workspace_move import (
    MoveRefused,
    check_target_is_fresh,
    copy_order,
    move_workspace,
    parents_first,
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
