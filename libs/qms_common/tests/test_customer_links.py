import sqlite3

import pytest

from qms_common.customer_links import (
    backfill_customer_links,
    current_customer_names,
    customer_id_for_historical_name,
    customer_link_usage,
    customer_name_aliases,
    ensure_all_customer_links,
    ensure_customer_link,
    propagate_customer_rename,
)


def _registry(connection):
    connection.execute(
        "CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT, is_customer INTEGER, updated_at TEXT)"
    )
    connection.executemany(
        "INSERT INTO customers VALUES (?, ?, ?, ?)",
        [("acme", "ACME", 1, "2026-01-01"), ("steel", "STEEL SUPPLY", 0, "2026-01-01")],
    )


@pytest.fixture
def connection():
    connection = sqlite3.connect(":memory:")
    for table in ("purchase_orders", "quotes"):
        connection.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, customer TEXT NOT NULL DEFAULT '')")
    yield connection
    connection.close()


def _links(connection, table):
    return dict(connection.execute(f"SELECT id, customer_id FROM {table} ORDER BY id"))


def test_saves_link_by_name_and_walk_ins_stay_unlinked(connection):
    _registry(connection)
    ensure_all_customer_links(connection)
    connection.executemany(
        "INSERT INTO purchase_orders (id, customer) VALUES (?, ?)",
        [("1", " acme "), ("2", "WALK IN - ONLINE"), ("3", "STEEL SUPPLY"), ("4", "")],
    )
    assert _links(connection, "purchase_orders") == {"1": "acme", "2": None, "3": None, "4": None}

    connection.execute("UPDATE purchase_orders SET customer = 'ACME' WHERE id = '2'")
    connection.execute("UPDATE purchase_orders SET customer = 'Someone else' WHERE id = '1'")
    assert _links(connection, "purchase_orders")["2"] == "acme"
    assert _links(connection, "purchase_orders")["1"] is None


def test_explicit_link_is_kept_and_unchanged_name_keeps_link(connection):
    _registry(connection)
    ensure_all_customer_links(connection)
    connection.execute("INSERT INTO quotes (id, customer, customer_id) VALUES ('q', 'OLD ACME', 'acme')")
    connection.execute("UPDATE quotes SET customer = 'OLD ACME' WHERE id = 'q'")
    assert _links(connection, "quotes") == {"q": "acme"}


def test_column_first_then_triggers_and_backfill_once_registry_exists(connection):
    connection.execute("INSERT INTO purchase_orders VALUES ('1', 'ACME')")
    ensure_customer_link(connection, "purchase_orders")
    assert _links(connection, "purchase_orders") == {"1": None}
    assert not connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'trigger'").fetchone()

    _registry(connection)
    ensure_customer_link(connection, "purchase_orders")
    assert _links(connection, "purchase_orders") == {"1": "acme"}
    ensure_customer_link(connection, "purchase_orders")  # idempotent
    with pytest.raises(ValueError):
        ensure_customer_link(connection, "employees")


def test_rename_rewrites_working_records_but_not_paperwork(connection):
    _registry(connection)
    ensure_all_customer_links(connection)
    connection.execute("INSERT INTO purchase_orders VALUES ('po', 'ACME', NULL)")
    connection.execute("INSERT INTO quotes VALUES ('q', 'ACME', NULL)")

    connection.execute("UPDATE customers SET name = 'ACME INDUSTRIES' WHERE id = 'acme'")
    assert propagate_customer_rename(connection, "acme", "ACME INDUSTRIES") == 1

    assert connection.execute("SELECT customer, customer_id FROM purchase_orders").fetchone() == (
        "ACME INDUSTRIES", "acme"
    )
    assert connection.execute("SELECT customer, customer_id FROM quotes").fetchone() == ("ACME", "acme")
    assert customer_id_for_historical_name(connection, "acme") == "acme"
    assert sorted(customer_name_aliases(connection, "ACME INDUSTRIES")) == ["ACME", "ACME INDUSTRIES"]
    assert customer_name_aliases(connection, "WALK IN") == ["WALK IN"]
    assert customer_name_aliases(connection, " ") == []
    assert current_customer_names(connection)["acme"] == "ACME INDUSTRIES"


def test_usage_and_backfill_clears_dangling_links(connection):
    _registry(connection)
    ensure_all_customer_links(connection)
    connection.execute("INSERT INTO purchase_orders VALUES ('1', 'ACME', NULL)")
    connection.execute("INSERT INTO quotes VALUES ('q', 'GONE', 'missing')")
    assert customer_link_usage(connection, "acme") == {"purchase_orders": 1}
    assert customer_link_usage(connection, "steel") == {}

    backfill_customer_links(connection)
    assert _links(connection, "quotes") == {"q": None}


def test_backfill_for_one_name(connection):
    connection.execute("INSERT INTO purchase_orders VALUES ('1', 'ACME')")
    connection.execute("INSERT INTO purchase_orders VALUES ('2', 'NEW CO')")
    ensure_customer_link(connection, "purchase_orders")
    _registry(connection)
    connection.execute("INSERT INTO customers VALUES ('new', 'NEW CO', 1, '2026-02-01')")
    assert backfill_customer_links(connection, name="new co") == 1
    assert _links(connection, "purchase_orders") == {"1": None, "2": "new"}

def test_stray_link_triggers_on_unlinked_tables_are_removed(connection):
    _registry(connection)
    connection.execute("CREATE TABLE material_plans (id TEXT PRIMARY KEY, name TEXT, customer_id TEXT)")
    connection.execute(
        'CREATE TRIGGER "material_plans_customer_link_insert" AFTER INSERT ON material_plans '
        "WHEN NEW.customer_id IS NULL BEGIN UPDATE material_plans SET customer_id = NEW.customer; END"
    )
    with pytest.raises(sqlite3.OperationalError, match="NEW.customer"):
        connection.execute("INSERT INTO material_plans (id, name) VALUES ('broken', 'x')")

    ensure_all_customer_links(connection)
    connection.execute("INSERT INTO material_plans (id, name) VALUES ('p', 'x')")
    triggers = {row[0] for row in connection.execute("SELECT tbl_name FROM sqlite_master WHERE type = 'trigger'")}
    assert triggers == {"purchase_orders", "quotes"}
