"""Opening modules on an up-to-date database must not write to it (see qms_common.database.schema_setup)."""

import importlib

import pytest

from qms_common import database

SCHEMA_FUNCTIONS = (
    "qms_common.company_profile:ensure_schema",
    "qms_common.document_cleanup:ensure_schema",
    "qms_common.record_folders:ensure_schema",
    "customer_registry.persistence:ensure_schema",
    "employee_registry.persistence:ensure_schema",
    "time_tracker.persistence:ensure_schema",
    "part_builder.persistence:ensure_schema",
    "quote_builder.persistence:ensure_schema",
    "po_builder.persistence:ensure_schema",
    "job_traveler.persistence:ensure_schema",
    "invoicing.persistence:ensure_schema",
    "master_schedule.persistence:ensure_schema",
    "material_certificates.persistence:ensure_schema",
    "material_planner.persistence:ensure_schema",
    "tooling_library.persistence:ensure_schema",
    "crystal_ball.persistence:ensure_schema",
    "expense_tracker.persistence:ensure_schema",
    "finance.persistence:ensure_schema",
)


def _function(target):
    module, name = target.split(":")
    return getattr(importlib.import_module(module), name)


def _change_counter(path):
    with open(path, "rb") as handle:
        handle.seek(24)
        return int.from_bytes(handle.read(4), "big")


@pytest.fixture
def migrated_database(tmp_path):
    path = database.create_database_file(tmp_path / "open_erp.sqlite3")
    with database.open_connection(path) as connection:
        for target in SCHEMA_FUNCTIONS:
            _function(target)(connection)
    return path


def test_fresh_process_opening_every_module_does_not_write(migrated_database):
    before = _change_counter(migrated_database)
    database.reset_schema_cache()
    for target in SCHEMA_FUNCTIONS:
        with database.open_connection(migrated_database) as connection:
            _function(target)(connection)
            assert not connection.in_transaction, target
    assert _change_counter(migrated_database) == before


def test_repeat_schema_checks_only_read_a_few_statements(migrated_database):
    with database.open_connection(migrated_database) as connection:
        for target in SCHEMA_FUNCTIONS:
            _function(target)(connection)
        statements = []
        connection.set_trace_callback(statements.append)
        for target in SCHEMA_FUNCTIONS:
            _function(target)(connection)
    assert all(statement.lstrip().upper().startswith(("SELECT", "PRAGMA")) for statement in statements)
    assert len(statements) <= 6 * len(SCHEMA_FUNCTIONS)
