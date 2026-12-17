import json
from datetime import date, datetime, time, timedelta, timezone
import shutil
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

from master_front_end.__main__ import _prepare_database
from master_front_end.access import Access
from invoicing.invoice_model import Invoice
from invoicing.persistence import InvoiceStore
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common.database import configure_database, create_database_file, open_connection

from master_schedule.persistence import ScheduleStore, ensure_schema
from master_schedule.agent_api import (
    AgentApiServer, CAPABILITIES, RemoteAgentReads, SESSION_IDLE_SECONDS, add_material_plan_lines, list_record_documents,
    open_erp_module, open_part_build, open_record_document, open_saved_record, propose_part_step_edit, query_contacts,
    query_crystal_ball_parts, query_jobs, query_ordered_together, query_blankets, query_part_operations,
    query_order_materials, query_record_timestamps, show_crystal_ball_parts, show_saved_document,
)
from master_schedule.record_timestamps import SOURCES, search_timestamps


@pytest.fixture
def schedule_database(tmp_path):
    path = create_database_file(tmp_path / "training.sqlite3")
    configure_database(path)
    _prepare_database(path)
    with open_connection(path) as connection:
        ensure_schema(connection)
    return path


def _add_job(path, name, due_date, work_center="Mill", customer="Sampleton"):
    order = PurchaseOrder(po_number=f"PO-{name}", customer=customer, date_received="2026-01-01")
    order.add_line_item(name, "A", 5, due_date.isoformat())
    PurchaseOrderStore.save(order)
    line = order.line_items[0]
    with open_connection(path) as connection:
        connection.execute(
            "INSERT INTO jobs (id, purchase_order_id, purchase_order_line_item_id, part_number, revision, "
            "quantity, due_date, customer, po_number, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'A', 5, ?, ?, ?, 'Open', 'x', 'x')",
            (f"job-{name}", order.entity_id, line.entity_id, name, due_date.isoformat(), customer, order.po_number),
        )
        connection.execute(
            "INSERT INTO shop_board_cards (line_id, location, version, source, updated_at) "
            "VALUES (?, ?, 1, 'test', 'x')",
            (line.entity_id, work_center),
        )


def _post(server, route, payload, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(
        f"http://127.0.0.1:{server.port}{route}",
        data=json.dumps(payload).encode(),
        headers=headers,
        method="POST",
    )
    with urlopen(request, timeout=3) as response:
        return response.status, json.loads(response.read())


def test_job_queries_reuse_schedule_data_without_reading_financial_tables(schedule_database):
    today = date(2026, 12, 4)
    _add_job(schedule_database, "OVERDUE-MILL", today - timedelta(days=1))
    _add_job(schedule_database, "SOON-MILL", today + timedelta(days=3))
    _add_job(schedule_database, "LATER-LATHE", today + timedelta(days=10), "Lathe", "Other Customer")
    with open_connection(schedule_database) as connection:
        connection.execute("DELETE FROM schema_migrations WHERE module='master_schedule'")
        connection.execute("DROP TABLE invoice_line_items")
        connection.execute("DROP TABLE invoices")
        connection.execute("DROP TABLE quote_line_items")
        connection.execute("DROP TABLE quotes")
        connection.execute("DROP TABLE customers")

    access = Access(permissions=frozenset({"master_schedule"}))
    result = query_jobs(
        schedule_database,
        access,
        {"filters": {"due": "overdue_or_this_week", "work_center": "mill"}},
        today=today,
    )
    assert result["total"] == 2
    assert {record["part_number"] for record in result["records"]} == {"OVERDUE-MILL", "SOON-MILL"}
    assert all(record["status"] == "IN PROCESS" for record in result["records"])
    assert not any({"unit_price", "price", "invoice", "terms"} & record.keys() for record in result["records"])
    with open_connection(schedule_database) as connection:
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE module='master_schedule'"
        ).fetchone() is None


def test_status_grouping_and_filters_use_schedule_status(schedule_database):
    today = date(2026, 12, 4)
    _add_job(schedule_database, "MILL-A", today + timedelta(days=1), "Mill")
    _add_job(schedule_database, "LATHE-B", today + timedelta(days=1), "Lathe")
    result = query_jobs(
        schedule_database,
        Access(),
        {"filters": {"customer": "sample", "part_number": "mill"}, "group_by": "status"},
        today=today,
    )
    assert result["total"] == 1
    assert result["groups"] == [{"status": "IN PROCESS", "count": 1}]


def test_multiple_saved_jobs_on_one_line_are_counted_without_choosing_one(schedule_database):
    _add_job(schedule_database, "DUPLICATE", date(2026, 12, 5))
    with open_connection(schedule_database) as connection:
        line_id = connection.execute(
            "SELECT id FROM purchase_order_line_items WHERE part_number='DUPLICATE'"
        ).fetchone()["id"]
        connection.execute(
            "INSERT INTO jobs (id, purchase_order_line_item_id, part_number, revision, quantity, "
            "due_date, customer, po_number, status, created_at, updated_at) "
            "VALUES ('job-duplicate-2', ?, 'DUPLICATE', 'A', 5, '2026-12-05', "
            "'Sampleton', 'PO-DUPLICATE', 'Open', 'x', 'x')",
            (line_id,),
        )
    result = query_jobs(schedule_database, Access(), {"filters": {}})
    assert result["total"] == 2
    assert len(result["records"]) == 1
    assert result["records"][0]["job_count"] == 2
    grouped = query_jobs(schedule_database, Access(), {"filters": {}, "group_by": "status"})
    assert grouped["groups"] == [{"status": "IN PROCESS", "count": 2}]


@pytest.mark.parametrize("query", [
    {"filters": {"include_components": 1}},
    {"filters": {"unknown": "value"}},
    {"filters": {"due": "next_month"}},
    {"filters": {"due_after": "2026-12-10", "due_before": "2026-12-01"}},
    {"group_by": "customer"},
])
def test_job_query_rejects_unsupported_or_malformed_filters(schedule_database, query):
    with pytest.raises(ValueError):
        query_jobs(schedule_database, Access(), query, today=date(2026, 12, 4))


def test_component_jobs_require_the_open_erp_permission(schedule_database):
    with pytest.raises(PermissionError, match="component-job"):
        query_jobs(
            schedule_database,
            Access(permissions=frozenset({"master_schedule"})),
            {"filters": {"include_components": True}},
        )


def test_blanket_reconciliation_includes_closed_releases_and_invoiced_quantities(schedule_database, monkeypatch):
    blanket = PurchaseOrder(po_number="B-100", customer="Sampleton", order_type="Blanket")
    blanket.add_line_item("PART-A", "B", 100, "2027-01-01")
    blanket.add_line_item("PART-B", "", 10, "2027-01-01")
    blanket.add_line_item("PART-C", "C", 4, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    releases = []
    for number, part, revision, quantity in ((1, "PART-A", "B", 20), (2, "PART-A", "B", 30),
                                              (3, "PART-B", "", 10), (4, "PART-C", "C", 4)):
        release = PurchaseOrder(po_number="B-100", customer="Sampleton", order_type="Release",
                                blanket_order_id=blanket.entity_id, release_number=number)
        release.add_line_item(part, revision, quantity, "2026-12-20")
        PurchaseOrderStore.save(release)
        releases.append(release)
    # Simulate a historical invoice on a balance line, which current workflows no longer allow.
    with open_connection(schedule_database) as connection:
        connection.execute("UPDATE purchase_orders SET order_type='Standard' WHERE id=?", (blanket.entity_id,))
    for order, amount in ((blanket, 5), (releases[0], 20), (releases[1], 10)):
        invoice = Invoice(invoice_number=f"INV-{amount}", date="2026-12-01", purchase_order_id=order.entity_id)
        line = order.line_items[0]
        invoice.add_line_item(line.entity_id, line.part_number, line.revision, quantity_invoiced=amount, price_each=9)
        InvoiceStore.save(invoice, as_new=True)
    PurchaseOrderStore.set_line_closed(releases[0].line_items[0].entity_id, True)
    with open_connection(schedule_database) as connection:
        connection.execute("UPDATE purchase_orders SET order_type='Blanket' WHERE id=?", (blanket.entity_id,))
        connection.execute("UPDATE purchase_order_line_items SET quantity=12 WHERE id=?",
                           (releases[2].line_items[0].entity_id,))
        connection.execute("UPDATE purchase_order_line_items SET part_number='ORPHAN' WHERE id=?",
                           (releases[3].line_items[0].entity_id,))
        connection.execute("DELETE FROM schema_migrations WHERE module='master_schedule'")

    result = query_blankets(schedule_database, Access(), {"po_number": "b-100"})
    assert result["total"] == 3 and result["matching_order_count"] == 1
    records = {record["part_number"]: record for record in result["records"]}
    first = records["PART-A"]
    assert (first["blanket_quantity"], first["released_quantity"], first["invoiced_quantity"]) == (100, 50, 35)
    assert (first["remaining_unreleased"], first["open_release_quantity"], first["total_needed"]) == (45, 20, 65)
    assert [(line["release_number"], line["quantity"], line["closed"]) for line in first["release_lines"]] == [
        (1, 20, True), (2, 30, False),
    ]
    assert first["balance_lines"][0]["invoiced_quantity"] == 5
    assert "exceeds" in records["PART-B"]["warnings"][0]
    assert records["PART-B"]["remaining_unreleased"] == 0
    assert result["unmatched_release_line_count"] == 1
    assert result["unmatched_release_lines"][0]["part_number"] == "ORPHAN"
    assert "price" not in json.dumps(result)
    monkeypatch.setattr("master_schedule.agent_api.MAX_BLANKET_LINES", 1)
    limited = query_blankets(schedule_database, Access(), {"po_number": "b-100"})
    assert any(record["lines_truncated"] for record in limited["records"])
    assert limited["unmatched_lines_truncated"]
    assert next(row for row in limited["records"] if row["part_number"] == "PART-A")["released_quantity"] == 50
    seen = []
    offset = 0
    while True:
        page = query_blankets(schedule_database, Access(), {"po_number": "b-100", "line_offset": offset})
        seen.extend(line for record in page["records"] for line in record["balance_lines"] + record["release_lines"])
        seen.extend(page["unmatched_release_lines"])
        if page["next_line_offset"] is None:
            break
        offset = page["next_line_offset"]
    assert len(seen) == 7
    assert sum(line["quantity"] for line in seen if line["release_number"] is not None) == 66
    with open_connection(schedule_database) as connection:
        assert connection.execute("SELECT 1 FROM schema_migrations WHERE module='master_schedule'").fetchone() is None


def test_blanket_reconciliation_handles_legacy_balances_and_ambiguous_orders(schedule_database, monkeypatch):
    legacy = PurchaseOrder(po_number="B-200", customer="Sampleton")
    legacy.add_line_item("PART-A", "A", 40, "2027-01-01")
    legacy.add_line_item("PART-A", "A", 10, "2026-12-01")
    PurchaseOrderStore.save(legacy)
    ScheduleStore.set_manual_status(legacy.line_items[0].entity_id, "BLANKET")
    other = PurchaseOrder(po_number="B-200", customer="Other", order_type="Blanket")
    other.add_line_item("PART-A", "A", 15, "2027-01-01")
    PurchaseOrderStore.save(other)
    result = query_blankets(schedule_database, Access(), {"po_number": "B-200"})
    assert result["matching_order_count"] == 2
    record = next(row for row in result["records"] if row["customer"] == "Sampleton")
    assert record["type"] == "legacy_balance"
    assert (record["blanket_quantity"], record["released_quantity"], record["remaining_unreleased"]) == (50, 10, 40)
    filtered = query_blankets(schedule_database, Access(), {"po_number": "B-200", "customer": "other"})
    assert filtered["matching_order_count"] == 1 and filtered["records"][0]["customer"] == "Other"
    monkeypatch.setattr("master_schedule.agent_api.MAX_RECORDS", 1)
    first = query_blankets(schedule_database, Access(), {"po_number": "B-200"})
    second = query_blankets(schedule_database, Access(), {
        "po_number": "B-200", "record_offset": first["next_record_offset"],
    })
    assert first["truncated"] and not second["truncated"] and second["next_record_offset"] is None
    assert first["records"][0]["customer"] != second["records"][0]["customer"]


def test_blanket_query_reports_release_without_any_matching_balance(schedule_database):
    blanket = PurchaseOrder(po_number="B-300", customer="Sampleton", order_type="Blanket")
    blanket.add_line_item("PART-A", "A", 10, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(po_number="B-300", customer="Sampleton", order_type="Release",
                            blanket_order_id=blanket.entity_id, release_number=1)
    release.add_line_item("PART-A", "A", 5, "2026-12-01")
    PurchaseOrderStore.save(release)
    with open_connection(schedule_database) as connection:
        connection.execute("DELETE FROM purchase_order_line_items WHERE id=?", (blanket.line_items[0].entity_id,))
    result = query_blankets(schedule_database, Access(), {"po_number": "B-300"})
    assert result["records"] == [] and result["matching_order_count"] == 1
    assert result["orders_without_blanket_lines"][0]["blanket_ref"] == blanket.entity_id
    assert result["unmatched_release_lines"][0]["part_number"] == "PART-A"


def test_blanket_query_requires_permission_valid_input_and_pairing(schedule_database):
    with pytest.raises(PermissionError):
        query_blankets(schedule_database, Access(permissions=frozenset()), {"po_number": "B-1"})
    for request in ({}, {"po_number": ""}, {"po_number": 10}, {"po_number": "B-1", "extra": True},
                    {"po_number": "B-1", "record_offset": -1}, {"po_number": "B-1", "line_offset": True}):
        with pytest.raises(ValueError):
            query_blankets(schedule_database, Access(), request)
    server = AgentApiServer(schedule_database, Access())
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/blankets/query", {"po_number": "B-1"})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "blankets.query" in paired["capabilities"]
        _, result = _post(server, "/v1/blankets/query", {"po_number": "B-1"}, paired["access_token"])
        assert result["records"] == [] and result["total"] == 0
    finally:
        server.stop()


def test_query_rejects_a_database_replaced_after_api_start(schedule_database, tmp_path):
    stat = schedule_database.stat()
    identity = (stat.st_dev, stat.st_ino)
    replacement = tmp_path / "replacement.sqlite3"
    shutil.copyfile(schedule_database, replacement)
    replacement.replace(schedule_database)
    with pytest.raises(OSError, match="changed after the Agent API started"):
        query_jobs(
            schedule_database, Access(), {"filters": {}},
            expected_identity=identity,
        )
    with pytest.raises(OSError, match="changed after the Agent API started"):
        query_record_timestamps(
            schedule_database, Access(), {"kind": "quote"},
            expected_identity=identity,
        )


def _insert_timestamp_quote(connection, identity, created, updated, customer="Sampleton"):
    connection.execute(
        """INSERT INTO quotes
           (id, customer, quote_number, part_number, revision, part_cost_snapshot, created_at, updated_at)
           VALUES (?, ?, ?, 'PART-1', 'A', 98765, ?, ?)""",
        (identity, customer, identity, created, updated),
    )


def test_record_timestamps_filter_and_order_precise_instants_without_financial_fields(schedule_database):
    with open_connection(schedule_database) as connection:
        for identity, created, updated in (
            ("earlier", "2026-12-01T00:00:00+00:00", "2026-12-06T12:00:00.123400+00:00"),
            ("newer", "2026-12-05T00:00:00+00:00", "2026-12-06T14:00:00.123401+02:00"),
            ("boundary", "2026-11-30T00:00:00+00:00", "2026-12-01T18:00:00+00:00"),
            ("too_old", "2026-11-30T00:00:00+00:00", "2026-12-01T17:59:59.999999+00:00"),
            ("future", "2026-12-01T00:00:00+00:00", "2026-12-06T18:01:00+00:00"),
            ("invalid", "2026-12-01T00:00:00+00:00", "not a timestamp"),
            ("missing", "2026-12-01T00:00:00+00:00", ""),
        ):
            _insert_timestamp_quote(connection, identity, created, updated)
        _insert_timestamp_quote(connection, "different_customer", "2026-12-01T00:00:00+00:00",
                                "2026-12-06T13:00:00+00:00", customer="Other")

    now = datetime(2026, 12, 6, 18, tzinfo=timezone.utc)
    request = {"kind": "quote", "last_days": 5, "customer": " sampleton ", "limit": 2}
    first = query_record_timestamps(schedule_database, Access(), request, now=now)
    with open_connection(schedule_database) as connection:
        # The PostgreSQL adapter exposes execute, but cannot register SQLite functions.
        portable = search_timestamps(SimpleNamespace(execute=connection.execute), Access(), request, now=now)
    assert portable == {key: value for key, value in first.items() if key != "api_version"}
    assert first["timestamp"] == "updated_at"
    assert first["total"] == 3 and first["truncated"]
    assert first["invalid_timestamps"] == 1 and first["missing_timestamps"] == 1
    assert [row["number"] for row in first["records"]] == ["newer", "earlier"]
    assert first["records"][0]["timestamp_local"]
    assert set(first["records"][0]) == {
        "record_ref", "number", "customer", "part_number", "revision", "created_at", "updated_at", "timestamp_local",
    }
    assert "98765" not in json.dumps(first)
    second = query_record_timestamps(schedule_database, Access(), {**request, "offset": 2}, now=now)
    assert [row["number"] for row in second["records"]] == ["boundary"] and not second["truncated"]
    created = query_record_timestamps(
        schedule_database, Access(),
        {"kind": "quote", "timestamp": "created_at", "order": "newest", "customer": "Sampleton", "limit": 1},
        now=now,
    )
    assert created["records"][0]["number"] == "newer"


def test_record_timestamp_date_range_uses_inclusive_local_calendar_days(schedule_database):
    day = date(2026, 12, 5)
    start = datetime.combine(day, time.min).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min).astimezone(timezone.utc)
    with open_connection(schedule_database) as connection:
        for identity, stamp in (
            ("before", start - timedelta(microseconds=1)),
            ("start", start),
            ("end", end - timedelta(microseconds=1)),
            ("after", end),
        ):
            _insert_timestamp_quote(connection, identity, stamp.isoformat(), stamp.isoformat())
    result = query_record_timestamps(
        schedule_database, Access(), {"kind": "quote", "date_from": day.isoformat(), "date_to": day.isoformat()},
    )
    assert [row["number"] for row in result["records"]] == ["end", "start"]
    assert result["from_inclusive_utc"] == start.isoformat()
    assert result["until_utc"] == end.isoformat() and result["until_inclusive"] is False


def test_record_timestamp_search_respects_each_module_and_time_tracker_scope(schedule_database):
    with open_connection(schedule_database) as connection:
        connection.executemany("INSERT INTO employees (id, name) VALUES (?, ?)", [
            ("emp-a", "Example A"), ("emp-b", "Example B"),
        ])
        connection.executemany(
            "INSERT INTO work_sessions (id, employee_id, start, end, notes) VALUES (?, ?, ?, ?, ?)",
            [
                ("session-a", "emp-a", "2026-12-05T08:00", "2026-12-05T09:00", "private note A"),
                ("session-b", "emp-b", "2026-12-05T10:00", "2026-12-05T11:00", "private note B"),
            ],
        )
    access = Access(permissions=frozenset({"master_schedule", "time_tracker"}), employee_id="emp-a")
    with pytest.raises(PermissionError, match="Quote Builder"):
        query_record_timestamps(schedule_database, access, {"kind": "quote"})
    own = query_record_timestamps(schedule_database, access, {"kind": "work_session"})
    assert own["timestamp"] == "started_at"
    assert [row["employee"] for row in own["records"]] == ["Example A"]
    assert "without UTC offsets" in own["timezone_note"]
    assert "private note" not in json.dumps(own) and "emp-a" not in json.dumps(own)
    assert query_record_timestamps(schedule_database, access, {
        "kind": "work_session", "employee": "Example B",
    })["total"] == 0
    with pytest.raises(PermissionError, match="signed-in employee"):
        query_record_timestamps(schedule_database, Access(permissions=access.permissions), {"kind": "work_session"})
    admin = Access(permissions=frozenset({"master_schedule", "time_tracker", "access_admin"}), employee_id="emp-a")
    all_sessions = query_record_timestamps(schedule_database, admin, {"kind": "work_session", "timestamp": "ended_at"})
    assert [row["employee"] for row in all_sessions["records"]] == ["Example B", "Example A"]


def test_record_timestamps_keep_schedule_components_and_finance_within_permissions(schedule_database):
    from finance.persistence import ensure_schema as ensure_finance_schema

    _add_job(schedule_database, "ASSEMBLY", date(2026, 12, 12))
    with open_connection(schedule_database) as connection:
        line = connection.execute(
            "SELECT id, purchase_order_id FROM purchase_order_line_items WHERE part_number = 'ASSEMBLY'"
        ).fetchone()
        connection.execute(
            """INSERT INTO jobs (id, purchase_order_id, purchase_order_line_item_id, part_number, revision,
                                 customer, po_number, parent_job_id, created_at, updated_at)
               VALUES ('component-1', ?, ?, 'COMPONENT', 'A', 'Sampleton', 'PO-ASSEMBLY',
                       'job-ASSEMBLY', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')""",
            (line["purchase_order_id"], line["id"]),
        )
        connection.executemany(
            """INSERT INTO master_schedule_line_notes (purchase_order_line_item_id, comment, updated_at)
               VALUES (?, 'private schedule note', '2026-12-02T00:00:00+00:00')""",
            [(line["id"],), ("component-1",)],
        )
        ensure_finance_schema(connection)
        connection.execute("INSERT INTO expense_categories (id, name) VALUES ('category-1', 'Sample category')")
        connection.execute(
            "INSERT INTO finance_tax_mappings VALUES ('category-1', 'private classification', '2026-12-03T00:00:00+00:00')"
        )

    limited = Access(permissions=frozenset({"master_schedule"}))
    notes = query_record_timestamps(schedule_database, limited, {"kind": "schedule_note"})
    assert [row["part_number"] for row in notes["records"]] == ["ASSEMBLY"]
    assert "private schedule note" not in json.dumps(notes) and "component-1" not in json.dumps(notes)
    with pytest.raises(PermissionError, match="Job Builder"):
        query_record_timestamps(schedule_database, limited, {"kind": "schedule_component_note"})
    with pytest.raises(PermissionError, match="Finance"):
        query_record_timestamps(schedule_database, limited, {"kind": "finance_tax_mapping"})

    access = Access(permissions=frozenset({"master_schedule", "job_traveler", "finance"}))
    components = query_record_timestamps(
        schedule_database, access, {"kind": "schedule_component_note", "part_number": "component"},
    )
    assert [(row["part_number"], row["number"]) for row in components["records"]] == [
        ("COMPONENT", "PO-ASSEMBLY"),
    ]
    assert "private schedule note" not in json.dumps(components)
    mapping = query_record_timestamps(schedule_database, access, {"kind": "finance_tax_mapping", "name": "sample category"})
    assert mapping["records"][0]["name"] == "Sample category"
    assert "private classification" not in json.dumps(mapping)


def test_record_timestamp_sources_work_without_schema_writes_or_arbitrary_tables(schedule_database):
    from crystal_ball.persistence import ensure_schema as ensure_crystal_schema
    from finance.persistence import ensure_schema as ensure_finance_schema
    from finance.reconciliation import ensure_schema as ensure_bank_schema

    with open_connection(schedule_database) as connection:
        ensure_crystal_schema(connection)
        ensure_finance_schema(connection)
        ensure_bank_schema(connection)
        migrations = connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    for kind, source in SOURCES.items():
        result = query_record_timestamps(schedule_database, Access(), {"kind": kind})
        assert result["kind"] == kind and result["module"] and "records" in result
        for field in source.filters:
            query_record_timestamps(schedule_database, Access(), {"kind": kind, field: "unmatched"})
        for timestamp in source.timestamps[1:]:
            query_record_timestamps(schedule_database, Access(), {"kind": kind, "timestamp": timestamp})
    with open_connection(schedule_database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] == migrations
    with pytest.raises(ValueError, match="kind must be"):
        query_record_timestamps(schedule_database, Access(), {"kind": "employee"})


def test_record_timestamps_report_uninitialized_module_without_creating_tables(schedule_database):
    with open_connection(schedule_database) as connection:
        connection.execute("DROP TABLE IF EXISTS crystal_ball_history")
        connection.execute("DROP TABLE IF EXISTS crystal_ball_parts")
    with pytest.raises(ValueError, match="Crystal Ball timestamp data is not available"):
        query_record_timestamps(schedule_database, Access(), {"kind": "crystal_ball_part"})
    with open_connection(schedule_database) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'crystal_ball_parts'"
        ).fetchone() is None


@pytest.mark.parametrize("payload", [
    {}, {"kind": "quotes"}, {"kind": "quote", "timestamp": "updated_at DESC"},
    {"kind": "quote", "last_days": True}, {"kind": "quote", "last_days": 0},
    {"kind": "quote", "last_days": 5, "date_from": "2026-12-01"},
    {"kind": "quote", "date_from": "2026-12-03", "date_to": "2026-12-01"},
    {"kind": "quote", "date_to": "2026-02-30"}, {"kind": "quote", "limit": 101},
    {"kind": "quote", "offset": -1}, {"kind": "quote", "employee": "Example"},
    {"kind": "quote", "customer": " "}, {"kind": "quote", "sql": "SELECT * FROM employees"},
])
def test_record_timestamp_search_rejects_invalid_requests(schedule_database, payload):
    with pytest.raises(ValueError):
        query_record_timestamps(schedule_database, Access(), payload)


def test_timestamp_route_requires_pairing_and_opens_the_exact_selected_quote(schedule_database):
    with open_connection(schedule_database) as connection:
        _insert_timestamp_quote(connection, "older", "2026-12-01T00:00:00+00:00", "2026-12-05T00:00:00+00:00")
        _insert_timestamp_quote(connection, "newer", "2026-12-04T00:00:00+00:00", "2026-12-06T00:00:00+00:00")
        connection.execute("UPDATE quotes SET quote_number = 'Q-SAME'")
    opened = []
    server = AgentApiServer(schedule_database, Access(), open_record=lambda value: opened.append(value) or True)
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/records/timestamps", {"kind": "quote"})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "records.timestamps" in paired["capabilities"]
        _, result = _post(server, "/v1/records/timestamps", {
            "kind": "quote", "timestamp": "created_at", "order": "oldest", "limit": 1,
        }, paired["access_token"])
        chosen = result["records"][0]
        assert chosen["record_ref"] == "older"
        request = {"kind": "quote", "number": chosen["number"], "customer": chosen["customer"],
                   "record_ref": chosen["record_ref"]}
        _, result = _post(server, "/v1/records/open", request, paired["access_token"])
        assert result["opened"] and opened[-1]["record_id"] == "older"
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/records/open", {**request, "number": "Q-WRONG"}, paired["access_token"])
        assert error.value.code == 400 and len(opened) == 1
        with open_connection(schedule_database) as connection:
            connection.execute("DELETE FROM quotes WHERE id = 'older'")
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/records/open", request, paired["access_token"])
        assert error.value.code == 400 and len(opened) == 1
    finally:
        server.stop()


def test_record_timestamp_po_release_reference_opens_the_selected_release(schedule_database):
    _plan_orders()
    result = query_record_timestamps(schedule_database, Access(), {"kind": "po", "number": "9001"})
    release = next(row for row in result["records"] if row["release_number"] == 2)
    opened = []
    request = {
        "kind": "po", "number": release["number"], "customer": release["customer"],
        "record_ref": release["record_ref"],
    }
    result = open_saved_record(schedule_database, Access(), request, lambda value: opened.append(value) or True)
    assert result["release_number"] == 2
    assert opened == [{"kind": "po", "record_id": release["record_ref"]}]
    with pytest.raises(ValueError, match="No saved"):
        open_saved_record(
            schedule_database, Access(), {**request, "release_number": 1}, lambda value: opened.append(value),
        )
    assert len(opened) == 1


def test_record_timestamp_part_result_opens_the_exact_saved_build(schedule_database):
    build_ref = _save_saw_part()
    result = query_record_timestamps(schedule_database, Access(), {"kind": "part", "part_number": "saw-100"})
    part = result["records"][0]
    opened = []
    response = open_part_build(
        schedule_database, Access(),
        {
            "build_ref": part["record_ref"], "part_number": part["part_number"],
            "revision": part["revision"], "customer": part["customer"],
        },
        lambda value: opened.append(value) or True,
    )
    assert response["opened"] and opened[0]["part_build_id"] == build_ref


def test_record_timestamp_invoice_reference_opens_selected_invoice(schedule_database):
    with open_connection(schedule_database) as connection:
        connection.executemany(
            """INSERT INTO invoices (id, invoice_number, customer, created_at, updated_at)
               VALUES (?, ?, 'Sampleton', ?, ?)""",
            [
                ("older", "INV-1", "2026-12-01T00:00:00+00:00", "2026-12-01T00:00:00+00:00"),
                ("newer", "INV-2", "2026-12-02T00:00:00+00:00", "2026-12-02T00:00:00+00:00"),
            ],
        )
    result = query_record_timestamps(
        schedule_database, Access(), {"kind": "invoice", "timestamp": "created_at", "order": "oldest", "limit": 1},
    )
    invoice = result["records"][0]
    opened = []
    request = {"kind": "invoice", "number": invoice["number"], "customer": invoice["customer"],
               "record_ref": invoice["record_ref"]}
    response = open_saved_record(schedule_database, Access(), request, lambda value: opened.append(value) or True)
    assert response["opened"] and opened == [{"kind": "invoice", "record_id": "older"}]
    with pytest.raises(ValueError, match="record reference"):
        open_saved_record(
            schedule_database, Access(), {**request, "record_ref": "newer"}, lambda value: opened.append(value),
        )
    assert len(opened) == 1


@pytest.mark.parametrize(("kind", "table", "number_column"), [
    ("quote", "quotes", "quote_number"),
    ("invoice", "invoices", "invoice_number"),
    ("po", "purchase_orders", "po_number"),
])
def test_record_timestamps_can_open_unnumbered_records_only_by_reference(
    schedule_database, kind, table, number_column,
):
    with open_connection(schedule_database) as connection:
        connection.execute(
            f"""INSERT INTO {table} (id, {number_column}, customer, created_at, updated_at)
                VALUES ('draft-id', '', 'Sampleton', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')"""
        )
    saved = query_record_timestamps(schedule_database, Access(), {"kind": kind})["records"][0]
    request = {"kind": kind, "number": saved["number"], "customer": saved["customer"],
               "record_ref": saved["record_ref"]}
    opened = []
    with pytest.raises(ValueError, match="number is required"):
        open_saved_record(
            schedule_database, Access(), {key: value for key, value in request.items() if key != "record_ref"},
            lambda value: opened.append(value),
        )
    response = open_saved_record(schedule_database, Access(), request, lambda value: opened.append(value) or True)
    assert response["opened"] and opened == [{"kind": kind, "record_id": "draft-id"}]
    if kind in {"quote", "invoice"}:
        with pytest.raises(ValueError, match="number is required"):
            show_saved_document(schedule_database, Access(), {"kind": kind, "number": ""}, lambda value: {})


def test_pairing_is_one_time_and_queries_require_the_paired_token(schedule_database):
    server = AgentApiServer(schedule_database, Access())
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/jobs/query", {"filters": {}})
        assert error.value.code == 401

        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert paired["database_name"] == "training.sqlite3"
        assert paired["capabilities"] == CAPABILITIES
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/pair", {"code": server.pairing_code})
        assert error.value.code == 403
        _, result = _post(server, "/v1/jobs/query", {"filters": {}}, paired["access_token"])
        assert result["records"] == []
    finally:
        server.stop()


@pytest.fixture(scope="module")
def erp_server():
    from erp_api.local import LocalApiServer

    with LocalApiServer() as server:
        yield server


def test_connected_agent_reads_and_resolves_edits_without_saving(schedule_database, erp_server):
    from dataclasses import replace

    from erp_api.client import ApiClient, ApiError
    from qms_common.database_targets import PostgreSQLTarget

    with pytest.raises(ApiError) as denied:
        RemoteAgentReads(ApiClient(erp_server.base_url, "wrong"))
    assert denied.value.status == 401
    build_id = _save_saw_part()
    remote = RemoteAgentReads(ApiClient(erp_server.base_url, erp_server.token))
    edits = []
    server = AgentApiServer(remote, Access(), edit_step=lambda edit: edits.append(edit) or True)
    try:
        _, pairing = _post(server, "/v1/pair", {"code": server.pairing_code})
        postgres = isinstance(schedule_database, PostgreSQLTarget)
        assert pairing["database_name"] == (schedule_database.database if postgres else schedule_database.name)
        token = pairing["access_token"]
        query = {"part_number": "SAW-100"}
        _, operations = _post(server, "/v1/parts/operations", query, token)
        assert operations == query_part_operations(schedule_database, Access(), query)
        assert "123.45" not in json.dumps(operations)
        _, result = _post(server, "/v1/parts/edit-step", _step_edit_request(build_id), token)
        assert result["staged"] and not result["saved"]
        assert edits[0]["part_build_id"] == build_id
        assert query_part_operations(schedule_database, Access(), query) == operations
        if postgres:
            configure_database(replace(schedule_database, database=f"{schedule_database.database}_different"))
        else:
            configure_database(create_database_file(schedule_database.with_name("different.sqlite3")))
        with pytest.raises(HTTPError) as changed:
            _post(server, "/v1/parts/edit-step", _step_edit_request(build_id), token)
        assert changed.value.code == 503 and len(edits) == 1
    finally:
        configure_database(schedule_database)
        server.stop()


def test_connected_agent_uses_desktop_permissions_not_assistant_fields(schedule_database, erp_server):
    from erp_api.client import ApiClient

    with open_connection(schedule_database) as connection:
        connection.executemany("INSERT INTO employees (id, name) VALUES (?, ?)", [("a", "Alice"), ("b", "Bob")])
        connection.executemany(
            'INSERT INTO work_sessions (id, employee_id, "start", "end", notes) VALUES (?, ?, ?, ?, ?)',
            [(emp, emp, "2026-12-05T08:00", "2026-12-05T09:00", "private") for emp in ("a", "b")],
        )
    remote = RemoteAgentReads(ApiClient(erp_server.base_url, erp_server.token))
    access = Access(permissions=frozenset({"master_schedule", "time_tracker"}), employee_id="a")
    server = AgentApiServer(remote, access)
    try:
        _, pairing = _post(server, "/v1/pair", {"code": server.pairing_code})
        token = pairing["access_token"]
        route = "/v1/records/timestamps"
        _, own = _post(server, route, {"kind": "work_session"}, token)
        assert [r["employee"] for r in own["records"]] == ["Alice"]
        assert "private" not in json.dumps(own)
        with pytest.raises(HTTPError) as bad:
            _post(server, route, {"kind": "work_session", "admin": True}, token)
        assert bad.value.code == 400
        with pytest.raises(HTTPError) as denied:
            _post(server, "/v1/jobs/query", {"filters": {"include_components": True}}, token)
        assert denied.value.code == 403
    finally:
        server.stop()


def test_connected_agent_schedule_and_plan_resolution_match_local(schedule_database, erp_server):
    from erp_api.client import ApiClient

    _plan_orders()
    _add_job(schedule_database, "MILL", date.today())
    remote = RemoteAgentReads(ApiClient(erp_server.base_url, erp_server.token))
    access = Access()
    for operation, local, query in (
        ("jobs", query_jobs, {}),
        ("blankets", query_blankets, {"po_number": "9001"}),
        ("order_materials", query_order_materials, {"number": "9001", "release_number": 2}),
        ("ordered_together", query_ordered_together, {}),
        ("crystal_ball_parts", query_crystal_ball_parts, {"parts": [{"part_number": "SAW-100"}]}),
        ("contacts", query_contacts, {"name": "Sampleton"}),
    ):
        assert remote.read(operation, access, query) == local(schedule_database, access, query)
    actions = []
    request = {"lines": [{"po_number": "9002", "part_number": "SAW-100", "revision": "B"}]}
    for source in (schedule_database, remote):
        add_material_plan_lines(source, access, request, lambda action: actions.append(action) or {})
    assert actions[0] == actions[1]


def _save_saw_part(part_number="SAW-100", revision="B", status="Active"):
    build = PartBuild(
        part_number=part_number,
        revision=revision,
        customer="Sampleton",
        operation_lines=[
            OperationLine(op_type="Saw", description="Cut 1.25 in. long from 1.0 in. bar", total_minutes=2, line_charge=9.5),
            OperationLine(op_type="Mill", description="Mill flats", total_minutes=12),
        ],
        expense_lines=[
            ExpenseLine(name="1.0 in. 6061 bar", stock_kind="bar", parts_per_container=80,
                        cost_per_container=123.45, bar_length_ft=12, cut_length_in=1.25),
            ExpenseLine(name="Outside anodize", cost=4.0),
        ],
    )
    build_id = PartBuildStore.save(build)
    if status != "Active":
        with open_connection() as connection:
            connection.execute("UPDATE part_builds SET status = ? WHERE id = ?", (status, build_id))
    return build_id


def test_part_operations_reuse_part_builder_steps_without_costs(schedule_database):
    _save_saw_part()
    result = query_part_operations(schedule_database, Access(), {"part_number": " saw-100 "})

    assert result["total"] == 1
    build = result["builds"][0]
    assert [(step["position"], step["op_type"], step["description"]) for step in build["steps"]] == [
        (1, "Saw", "Cut 1.25 in. long from 1.0 in. bar"),
        (2, "Mill", "Mill flats"),
    ]
    assert build["stock"] == [{
        "name": "1.0 in. 6061 bar", "stock_kind": "bar", "parts_per_bar_or_plate": 80,
        "bar_length_ft": 12, "bar_length_in": 0, "cut_length_in": 1.25,
        "part_dimension_x": 0, "part_dimension_y": 0, "plate_dimension_x": 0, "plate_dimension_y": 0,
    }]
    text = json.dumps(result)
    assert "9.5" not in text and "123.45" not in text and "anodize" not in text


def test_part_operations_list_active_builds_first_and_suggest_near_matches(schedule_database):
    _save_saw_part(revision="A", status="Obsolete")
    _save_saw_part(revision="B")

    result = query_part_operations(schedule_database, Access(), {"part_number": "SAW-100"})
    assert [(build["revision"], build["status"]) for build in result["builds"]] == [("B", "Active"), ("A", "Obsolete")]
    only_a = query_part_operations(schedule_database, Access(), {"part_number": "SAW-100", "revision": "a"})
    assert [build["revision"] for build in only_a["builds"]] == ["A"]

    missing = query_part_operations(schedule_database, Access(), {"part_number": "SAW"})
    assert missing["builds"] == [] and missing["similar_part_numbers"] == ["SAW-100"]


@pytest.mark.parametrize("request_body", [{}, {"part_number": ""}, {"part_number": "X", "sql": "1"}, {"part_number": 5}])
def test_part_operations_reject_malformed_requests(schedule_database, request_body):
    with pytest.raises(ValueError):
        query_part_operations(schedule_database, Access(), request_body)


def test_part_operations_require_part_builder_permission(schedule_database):
    _save_saw_part()
    with pytest.raises(PermissionError):
        query_part_operations(
            schedule_database, Access(permissions=frozenset({"master_schedule"})), {"part_number": "SAW-100"},
        )


def test_part_open_requires_permission_and_matching_saved_build(schedule_database):
    build_ref = _save_saw_part()
    request = {
        "build_ref": build_ref,
        "part_number": "SAW-100",
        "revision": "B",
        "customer": "Sampleton",
    }
    opened = []

    with pytest.raises(PermissionError):
        open_part_build(
            schedule_database, Access(permissions=frozenset({"master_schedule"})),
            request, lambda part: opened.append(part) or True,
        )
    with pytest.raises(ValueError, match="do not match"):
        open_part_build(
            schedule_database, Access(),
            {**request, "part_number": "OTHER"},
            lambda part: opened.append(part) or True,
        )
    result = open_part_build(schedule_database, Access(), request, lambda part: opened.append(part) or True)
    assert result["opened"] and not result["cancelled"]
    assert opened == [{
        "part_build_id": build_ref,
        "customer": "Sampleton",
        "part_number": "SAW-100",
        "revision": "B",
    }]
    cancelled = open_part_build(schedule_database, Access(), request, lambda _part: False)
    assert cancelled["cancelled"] and not cancelled["opened"]


def test_part_operations_route_requires_the_paired_token(schedule_database):
    _save_saw_part()
    server = AgentApiServer(schedule_database, Access())
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/parts/operations", {"part_number": "SAW-100"})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        _, result = _post(server, "/v1/parts/operations", {"part_number": "SAW-100"}, paired["access_token"])
        assert result["builds"][0]["steps"][0]["op_type"] == "Saw"
    finally:
        server.stop()


def test_part_open_route_is_authenticated_and_advertised(schedule_database):
    build_ref = _save_saw_part()
    opened = []
    server = AgentApiServer(schedule_database, Access(), open_part=lambda part: opened.append(part) or True)
    request = {
        "build_ref": build_ref,
        "part_number": "SAW-100",
        "revision": "B",
        "customer": "Sampleton",
    }
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/parts/open", request)
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "parts.open" in paired["capabilities"]
        _, result = _post(server, "/v1/parts/open", request, paired["access_token"])
        assert result["opened"] and len(opened) == 1
    finally:
        server.stop()


_MODULES = {"material_planner": "Material Planner", "finance": "Finance"}


def test_module_open_accepts_offered_modules_by_id_or_label_and_checks_permission(schedule_database):
    opened = []

    def open_module(module_id):
        opened.append(module_id)
        return True

    result = open_erp_module(Access(), {"module": " Material Planner "}, open_module, _MODULES)
    assert result == {"module": "material_planner", "label": "Material Planner", "opened": True}
    assert open_erp_module(Access(), {"module": "FINANCE"}, open_module, _MODULES)["module"] == "finance"
    with pytest.raises(ValueError, match="finance, material_planner"):
        open_erp_module(Access(), {"module": "employee_registry"}, open_module, _MODULES)
    with pytest.raises(ValueError):
        open_erp_module(Access(), {"module": "finance", "record": "1"}, open_module, _MODULES)
    with pytest.raises(PermissionError, match="Finance"):
        open_erp_module(Access(permissions=frozenset({"master_schedule"})), {"module": "finance"}, open_module, _MODULES)
    assert opened == ["material_planner", "finance"]


def test_module_open_route_is_authenticated_and_advertised(schedule_database):
    opened = []
    server = AgentApiServer(
        schedule_database, Access(), open_module=lambda module_id: opened.append(module_id) or True, modules=_MODULES,
    )
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/modules/open", {"module": "finance"})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "modules.open" in paired["capabilities"]
        _, result = _post(server, "/v1/modules/open", {"module": "finance"}, paired["access_token"])
        assert result["opened"] and opened == ["finance"]
    finally:
        server.stop()


def test_record_open_resolves_pos_releases_and_job_lines_without_guessing(schedule_database):
    _plan_orders()
    opened = []

    def open_record(request):
        opened.append(request)
        return True

    blanket = open_saved_record(schedule_database, Access(), {"kind": "po", "number": "9001"}, open_record)
    assert (blanket["order_type"], blanket["module"], blanket["opened"]) == ("Blanket", "PO Builder", True)
    release = open_saved_record(schedule_database, Access(), {"kind": "po", "number": "9001", "release_number": 2},
                                open_record)
    assert release["release_number"] == 2 and opened[1]["record_id"] != opened[0]["record_id"]

    with pytest.raises(ValueError, match="more than one line.*release 1.*release 2"):
        open_saved_record(schedule_database, Access(), {"kind": "job", "number": "9001"}, open_record)
    job = open_saved_record(schedule_database, Access(),
                            {"kind": "job", "number": "9002", "part_number": "other", "revision": "a"}, open_record)
    assert (job["line_number"], job["part_number"], job["module"]) == (2, "OTHER", "Job Builder")
    assert set(opened[-1]) == {"kind", "record_id", "line_id"} and opened[-1]["kind"] == "job"

    with pytest.raises(ValueError, match="No saved PO '9001' for 'Other Co'"):
        open_saved_record(schedule_database, Access(), {"kind": "po", "number": "9001", "customer": "Other Co"},
                          open_record)
    for bad in ({"kind": "expense", "number": "1"}, {"kind": "po"}, {"kind": "quote", "number": "1", "line_number": 1},
                {"kind": "job", "number": "9002", "line_number": 0}, {"kind": "po", "number": "9001", "sql": "1"}):
        with pytest.raises(ValueError):
            open_saved_record(schedule_database, Access(), bad, open_record)
    with pytest.raises(PermissionError, match="Job Builder"):
        open_saved_record(schedule_database, Access(permissions=frozenset({"master_schedule"})),
                          {"kind": "job", "number": "9002"}, open_record)
    assert len(opened) == 3

    kept = open_saved_record(schedule_database, Access(), {"kind": "po", "number": "9002"}, lambda _request: False)
    assert not kept["opened"] and "unsaved work" in kept["next_step"]


def test_record_open_shows_the_newest_quote_and_route_is_authenticated(schedule_database):
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    QuoteStore.save(Quote(customer="Acme Tooling", quote_number="Q-9", part_number="P1", revision="A"))
    newer = Quote(customer="Acme Tooling", quote_number="Q-9", part_number="P2", revision="A")
    QuoteStore.save(newer)
    opened = []
    server = AgentApiServer(schedule_database, Access(), open_record=lambda request: opened.append(request) or True)
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/records/open", {"kind": "quote", "number": "Q-9"})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "records.open" in paired["capabilities"]
        _, result = _post(server, "/v1/records/open", {"kind": "quote", "number": "q-9"}, paired["access_token"])
        assert result["opened"] and result["module"] == "Quote Builder" and result["customer"] == "Acme Tooling"
        assert opened == [{"kind": "quote", "record_id": newer.entity_id}]
    finally:
        server.stop()


def _save_orders_together():
    def save(number, due, *parts, customer="Sampleton"):
        order = PurchaseOrder(po_number=number, customer=customer)
        for part in parts:
            order.add_line_item(part, "A", 2, due)
        PurchaseOrderStore.save(order)

    for index, due in enumerate(("2024-03-01", "2025-06-01", "2026-11-01")):
        save(f"T-{index}", due, "SAW-100", "BRACKET")
        save(f"S-{index}", due, "PLATE")
        save(f"U-{index}", due, "SPACER")
    save("T-OLD", "2022-01-01", "SAW-100", "BRACKET")
    save("T-X", "2026-10-01", "SAW-100", "BRACKET", customer="Other Co")


def test_ordered_together_counts_recent_repeat_orders_by_due_date(schedule_database):
    _save_orders_together()
    today = lambda: date(2026, 12, 4)  # noqa: E731

    result = query_ordered_together(schedule_database, Access(), {}, today=today)
    assert result["due_from"] == "2023-12-04" and result["total"] == 1
    group = result["groups"][0]
    assert group["customer"] == "Sampleton" and group["times"] == 3 and group["last_due_date"] == "2026-11-01"
    assert group["parts"] == [{"part_number": "BRACKET", "revision": "A"}, {"part_number": "SAW-100", "revision": "A"}]
    assert group["orders"] == ["T-2", "T-1", "T-0"]
    assert query_ordered_together(schedule_database, Access(), {"years": 5, "min_orders": 4}, today=today)["total"] == 1

    by_day = query_ordered_together(schedule_database, Access(), {"together": "due_date", "pairs_only": True}, today=today)
    assert by_day["total"] == 6 and "due date" in by_day["definition"]
    assert query_ordered_together(schedule_database, Access(), {"part_number": "plate"}, today=today)["total"] == 0
    for bad in ({"years": 0}, {"min_orders": 1}, {"together": "week"}, {"pairs_only": "yes"}, {"sql": "1"}):
        with pytest.raises(ValueError):
            query_ordered_together(schedule_database, Access(), bad, today=today)
    with pytest.raises(PermissionError, match="Crystal Ball"):
        query_ordered_together(schedule_database, Access(permissions=frozenset({"master_schedule"})), {})


def test_ordered_together_excludes_legacy_blanket_balance_lines(schedule_database):
    for index in range(3):
        order = PurchaseOrder(po_number=f"LEGACY-{index}", customer="Sampleton")
        order.add_line_item("BALANCE", "A", 100, "2026-11-01")
        order.add_line_item("RELEASED", "A", 5, "2026-11-01")
        PurchaseOrderStore.save(order)
        with open_connection() as connection:
            connection.execute(
                "INSERT INTO master_schedule_line_notes "
                "(purchase_order_line_item_id, manual_status, updated_at) VALUES (?, 'BLANKET', '2026-12-04')",
                (order.line_items[0].entity_id,),
            )

    result = query_ordered_together(
        schedule_database, Access(), {}, today=lambda: date(2026, 12, 4),
    )
    assert result["total"] == 0
    assert result["groups"] == []


def test_crystal_ball_parts_are_validated_and_routes_are_authenticated(schedule_database):
    _save_orders_together()
    shown = []

    def show(request):
        shown.append(request)
        return {"opened": True, "found": 1}

    parts = [{"customer": "Sampleton", "part_number": "SAW-100", "revision": "A"},
             {"customer": "sampleton", "part_number": "saw-100", "revision": "a"},
             {"customer": "Sampleton", "part_number": "NEW", "revision": ""}]
    result = show_crystal_ball_parts(Access(), {"parts": parts, "label": " ordered together "}, show)
    assert (result["requested"], result["found"]) == (2, 1) and "1 are not in Crystal Ball" in result["next_step"]
    assert shown[0]["label"] == "ordered together" and shown[0]["parts"][0] == ["Sampleton", "SAW-100", "A"]
    for bad in ({"parts": []}, {"parts": [{"customer": "", "part_number": "P", "revision": ""}]},
                {"parts": [{"part_number": "P", "revision": ""}]}, {"parts": parts, "label": ""}, {"label": "x"}):
        with pytest.raises(ValueError):
            show_crystal_ball_parts(Access(), bad, show)
    with pytest.raises(PermissionError):
        show_crystal_ball_parts(Access(permissions=frozenset({"master_schedule"})), {"parts": parts}, show)

    server = AgentApiServer(schedule_database, Access(), show_crystal_ball=show)
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/parts/ordered-together", {})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert {"parts.ordered_together", "crystal_ball.show_parts"} <= set(paired["capabilities"])
        _, together = _post(server, "/v1/parts/ordered-together", {"years": 10}, paired["access_token"])
        assert together["groups"][0]["times"] >= 3
        _, result = _post(server, "/v1/crystal-ball/show-parts", {"parts": parts[:1]}, paired["access_token"])
        assert result["opened"] and shown[-1]["label"] == "assistant"
    finally:
        server.stop()


def test_crystal_ball_part_numbers_match_projections_without_prices_or_notes(schedule_database):
    from crystal_ball.persistence import CrystalBallStore

    _save_orders_together()
    CrystalBallStore.set_stock("Sampleton", "SAW-100", "A", 1, date(2026, 11, 30))
    CrystalBallStore.set_history("Sampleton", "SAW-100", "A", 2023, 10, 999.0)
    with open_connection(schedule_database) as connection:
        connection.execute(
            "UPDATE crystal_ball_parts SET notes = ? WHERE customer = ? AND part_number = ? AND revision = ?",
            ("private note that must not reach the model", "Sampleton", "SAW-100", "A"),
        )
    today = lambda: date(2026, 12, 4)  # noqa: E731

    both = query_crystal_ball_parts(schedule_database, Access(), {"parts": [{"part_number": " saw-100 "}]}, today=today)
    assert [part["customer"] for part in both["parts"]] == ["Other Co", "Sampleton"]
    result = query_crystal_ball_parts(
        schedule_database, Access(),
        {"parts": [{"part_number": "SAW-100", "revision": "a", "customer": "sampleton"}, {"part_number": "NOPE"}]},
        today=today,
    )
    part = result["parts"][0]
    assert (part["stock"], part["stock_checked"]) == (1, "2026-11-30")
    assert part["quantities"] == {"2022": 2, "2023": 10, "2024": 2, "2025": 2, "2026": 2}
    assert (part["average"], part["pace"], part["short"]) == (5, 2, 2)
    assert result["not_found"] == [{"part_number": "NOPE"}]
    assert "999" not in json.dumps(result)
    assert "notes" not in part and "private note" not in json.dumps(result)
    assert query_crystal_ball_parts(schedule_database, Access(), {"parts": [{"part_number": "PLATE"}]},
                                    today=today)["parts"][0]["stock"] is None
    for bad in ({}, {"parts": []}, {"parts": [{"revision": "A"}]}, {"parts": [{"part_number": " "}]},
                {"parts": [{"part_number": "P"}], "year": "2026"}, {"parts": [{"part_number": "P", "price": "1"}]}):
        with pytest.raises(ValueError):
            query_crystal_ball_parts(schedule_database, Access(), bad)
    with pytest.raises(PermissionError, match="Crystal Ball"):
        query_crystal_ball_parts(schedule_database, Access(permissions=frozenset({"master_schedule"})),
                                 {"parts": [{"part_number": "SAW-100"}]})

    server = AgentApiServer(schedule_database, Access())
    try:
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "crystal_ball.parts" in paired["capabilities"]
        _, routed = _post(server, "/v1/crystal-ball/parts", {"parts": [{"part_number": "SAW-100"}]},
                          paired["access_token"])
        assert len(routed["parts"]) == 2
    finally:
        server.stop()


def _step_edit_request(build_ref, **overrides):
    return {
        "build_ref": build_ref,
        "part_number": "SAW-100",
        "revision": "B",
        "customer": "Sampleton",
        "position": 1,
        "current": {"op_type": "Saw", "description": "Cut 1.25 in. long from 1.0 in. bar"},
        "changes": {"description": "Cut 1.30 in. long from 1.0 in. bar", "total_minutes": 3},
        **overrides,
    }


def test_step_edit_is_checked_against_the_saved_step_and_never_saved(schedule_database):
    build_ref = _save_saw_part()
    staged = []

    def stage(edit):
        staged.append(edit)
        return True

    for bad, message in (
        ({"current": {"op_type": "Saw", "description": "old text"}}, "changed since"),
        ({"position": 3}, "no step 3"),
        ({"changes": {"line_charge": 1}}, "changes must"),
        ({"changes": {"total_minutes": -1}}, "non-negative"),
        ({"changes": {"description": "Cut 1.25 in. long from 1.0 in. bar"}}, "already on step"),
        ({"part_number": "OTHER"}, "do not match"),
    ):
        with pytest.raises(ValueError, match=message):
            propose_part_step_edit(schedule_database, Access(), _step_edit_request(build_ref, **bad), stage)
    with pytest.raises(PermissionError):
        propose_part_step_edit(
            schedule_database, Access(permissions=frozenset({"master_schedule"})),
            _step_edit_request(build_ref), stage,
        )
    assert staged == []

    result = propose_part_step_edit(schedule_database, Access(), _step_edit_request(build_ref), stage)

    assert result["staged"] and not result["saved"]
    assert staged[0]["part_build_id"] == build_ref and staged[0]["position"] == 1
    assert staged[0]["changes"] == {"description": "Cut 1.30 in. long from 1.0 in. bar", "total_minutes": 3.0}
    assert PartBuildStore.load(build_ref).operation_lines[0].description == "Cut 1.25 in. long from 1.0 in. bar"
    cancelled = propose_part_step_edit(schedule_database, Access(), _step_edit_request(build_ref), lambda _edit: False)
    assert cancelled["cancelled"] and not cancelled["staged"]


def test_step_edit_route_is_authenticated_and_advertised(schedule_database):
    build_ref = _save_saw_part()
    staged = []
    server = AgentApiServer(schedule_database, Access(), edit_step=lambda edit: staged.append(edit) or True)
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/parts/edit-step", _step_edit_request(build_ref))
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "parts.edit_step" in paired["capabilities"]
        _, result = _post(server, "/v1/parts/edit-step", _step_edit_request(build_ref), paired["access_token"])
        assert result["staged"] and len(staged) == 1
    finally:
        server.stop()


def _plan_orders():
    _save_saw_part()
    blanket = PurchaseOrder(po_number="9001", customer="Sampleton", order_type="Blanket")
    blanket.add_line_item("SAW-100", "B", 40, "2027-01-01")
    blanket.add_line_item("BLANKET-ONLY", "A", 5, "2027-01-01")
    PurchaseOrderStore.save(blanket)
    for release_number, quantity in ((1, 4), (2, 6)):
        release = PurchaseOrder(po_number="9001", customer="Sampleton", order_type="Release",
                                blanket_order_id=blanket.entity_id, release_number=release_number)
        release.add_line_item("SAW-100", "B", quantity, "2026-12-20")
        PurchaseOrderStore.save(release)
    standard = PurchaseOrder(po_number="9002", customer="Sampleton")
    standard.add_line_item("SAW-100", "B", 3, "2026-12-20")
    standard.add_line_item("OTHER", "A", 2, "2026-12-20")
    PurchaseOrderStore.save(standard)
    PurchaseOrderStore.set_line_closed(standard.line_items[1].entity_id, True)


def test_order_materials_reads_closed_lines_and_preserves_blanket_release_scope(schedule_database, monkeypatch):
    _plan_orders()
    before = schedule_database.read_bytes()
    monkeypatch.setattr("master_schedule.agent_api.MAX_RECORDS", 1)
    first = query_order_materials(schedule_database, Access(), {"number": "9002"})
    assert first["total"] == 2 and first["truncated"]
    line = first["lines"][0]
    assert (line["line_number"], line["part_number"], line["revision"], line["quantity"]) == (1, "SAW-100", "B", 3)
    assert line["stock"][0]["name"] == "1.0 in. 6061 bar"
    assert "123.45" not in json.dumps(first)
    second = query_order_materials(schedule_database, Access(), {"number": "9002", "offset": 1})
    assert not second["truncated"]
    assert [(line["line_number"], line["part_number"], line["material_status"]) for line in second["lines"]] == [
        (2, "OTHER", "missing_build"),
    ]
    blanket = query_order_materials(schedule_database, Access(), {"number": "9001"})
    release = query_order_materials(schedule_database, Access(), {"number": "9001", "release_number": 2})
    assert blanket["order_type"] == "Blanket" and blanket["lines"][0]["quantity"] == 40
    assert release["release_number"] == 2 and release["lines"][0]["quantity"] == 6
    assert schedule_database.read_bytes() == before


def test_order_materials_paired_route_requires_both_module_permissions(schedule_database):
    from part_builder.operation_rates import PURCHASE_COMPONENT_OP_TYPE

    build = PartBuild(part_number="Ż-10", revision="A", customer="Sampleton", operation_lines=[
        OperationLine(op_type=PURCHASE_COMPONENT_OP_TYPE, description="MMC 9083K47", line_charge=891.23),
        OperationLine(op_type="Mill", description="Cut flats"),
    ])
    build_ref = PartBuildStore.save(build)
    order = PurchaseOrder(po_number="M-1", customer="Sampleton")
    order.add_line_item("ż-10", "A", 4, "2026-12-20", unit_price=654.32)
    order.add_line_item("ż-10", "B", 2, "2026-12-20", part_build_id=build_ref)
    PurchaseOrderStore.save(order)
    request = {"number": "M-1"}
    for module in ("po_builder", "part_builder"):
        with pytest.raises(PermissionError, match="requires PO Builder and Part Builder"):
            query_order_materials(schedule_database, Access(permissions=frozenset({module})), request)
    server = AgentApiServer(schedule_database, Access())
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/orders/materials", request)
        assert error.value.code == 401
        _, pairing = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "orders.materials" in pairing["capabilities"]
        _, result = _post(server, "/v1/orders/materials", request, pairing["access_token"])
        assert result["lines"][0]["material_operations"] == [
            {"position": 1, "op_type": PURCHASE_COMPONENT_OP_TYPE, "description": "MMC 9083K47",
             "supplier_references": [{"supplier": "MMC", "supplier_part": "9083K47", "source_position": 1}]},
        ]
        assert result["lines"][1]["material_status"] == "linked_build_mismatch"
        assert all(value not in json.dumps(result) for value in ("891.23", "654.32"))
        PartBuildStore.save(build, as_new=True)
        _, ambiguous = _post(server, "/v1/orders/materials", request, pairing["access_token"])
        assert ambiguous["lines"][0]["material_status"] == "ambiguous_build"
        assert ambiguous["lines"][0]["material_operations"] == []
    finally:
        server.stop()


def test_order_materials_reads_catalog_reference_only_from_adjacent_purchase_note(schedule_database):
    build = PartBuild(part_number="A-10", revision="A", customer="Sampleton", operation_lines=[
        OperationLine(op_type="Mill", description="Cut flats"),
        OperationLine(description="MMC 1000A1 >> 12FT"),
        OperationLine(op_type="Purchase Stock", description="6061 bar"),
        OperationLine(description="McMaster-Carr 2000A1 >> 6FT >> 123.45"),
        OperationLine(op_type="Purchase Stock", description="Steel plate"),
        OperationLine(description="MMC 3000A1 or 3000A2 >> 12FT"),
    ])
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="M-2", customer="Sampleton")
    order.add_line_item("A-10", "A", 4, "2026-12-20")
    PurchaseOrderStore.save(order)
    result = query_order_materials(schedule_database, Access(), {"number": "M-2"})
    assert result["lines"][0]["material_operations"] == [
        {"position": 3, "op_type": "Purchase Stock", "description": "6061 bar",
         "supplier_references": [{"supplier": "MMC", "supplier_part": "2000A1", "source_position": 4}]},
        {"position": 5, "op_type": "Purchase Stock", "description": "Steel plate"},
    ]


def _save_plan_lines(request):
    from material_planner.persistence import add_order_lines_to_plan, weekly_plan_name

    return add_order_lines_to_plan(
        weekly_plan_name(request["week_of"]), request["line_refs"],
        material=request["material"], notes=request["notes"],
    )


def test_plan_lines_resolve_open_po_lines_and_save_this_weeks_plan(schedule_database):
    from material_planner.persistence import MaterialPlanStore

    _plan_orders()
    legacy = PurchaseOrder(po_number="9003", customer="Sampleton")
    legacy.add_line_item("LEGACY-BALANCE", "A", 100, "2026-12-20")
    PurchaseOrderStore.save(legacy)
    with open_connection() as connection:
        connection.execute(
            "INSERT INTO master_schedule_line_notes "
            "(purchase_order_line_item_id, manual_status, updated_at) VALUES (?, 'BLANKET', '2026-12-04')",
            (legacy.line_items[0].entity_id,),
        )
    week = lambda: date(2026, 12, 4)  # noqa: E731
    for line, message in (
        ({"po_number": "9001", "part_number": "saw-100", "revision": "b"}, "more than one open line"),
        ({"po_number": "9002", "part_number": "OTHER", "revision": "A"}, "is closed"),
        ({"po_number": "9001", "part_number": "BLANKET-ONLY", "revision": "A"}, "blanket balances"),
        ({"po_number": "9003", "part_number": "LEGACY-BALANCE", "revision": "A"}, "blanket balances"),
    ):
        with pytest.raises(ValueError, match=message):
            add_material_plan_lines(schedule_database, Access(), {"lines": [line]}, _save_plan_lines, today=week)
    with pytest.raises(PermissionError):
        add_material_plan_lines(
            schedule_database, Access(permissions=frozenset({"master_schedule"})),
            {"lines": [{"po_number": "9002", "part_number": "SAW-100", "revision": "B"}]}, _save_plan_lines,
        )
    assert MaterialPlanStore.list_summaries() == []

    request = {
        "lines": [
            {"po_number": "9001", "part_number": "SAW-100", "revision": "B", "release_number": 2},
            {"po_number": "9002", "part_number": "SAW-100", "revision": "B"},
        ],
        "material": "6061 1.0 RD",
        "notes": "Added by assistant",
    }
    result = add_material_plan_lines(schedule_database, Access(), request, _save_plan_lines, today=week)

    assert result["saved"] and result["created"] and result["plan_name"] == "2026-49 Material List"
    assert [(line["po_number"], line["release_number"], line["quantity"]) for line in result["added"]] == [
        ("9001", 2, 6), ("9002", None, 3),
    ]
    assert result["added"][0]["max_cut_in"] == 1.25 and result["added"][0]["bar_length_in"] == 144
    assert result["added"][0]["material"] == "6061 1.0 RD"
    plan = MaterialPlanStore.load(MaterialPlanStore.list_summaries()[0]["id"])
    assert (plan.name, plan.notes, len(plan.lines)) == ("2026-49 Material List", "Added by assistant", 2)

    again = add_material_plan_lines(schedule_database, Access(), request, _save_plan_lines, today=week)
    assert not again["saved"] and not again["added"]
    assert {item["reason"] for item in again["skipped"]} == {"already in this plan"}
    assert len(MaterialPlanStore.load(plan.entity_id).lines) == 2


def test_plan_lines_route_is_authenticated_and_advertised(schedule_database):
    _plan_orders()
    server = AgentApiServer(schedule_database, Access(), add_plan_lines=_save_plan_lines)
    request = {"lines": [{"po_number": "9002", "part_number": "SAW-100", "revision": "B"}]}
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/material-plans/add-lines", request)
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert "material_plans.add_lines" in paired["capabilities"]
        _, result = _post(server, "/v1/material-plans/add-lines", request, paired["access_token"])
        assert result["saved"] and len(result["added"]) == 1
    finally:
        server.stop()


def _save_contacts():
    from customer_registry.customer_model import Contact, Customer
    from customer_registry.persistence import CustomerStore

    CustomerStore.save(Customer(
        name="Acme Tooling", customer_code="ACM", street_address="1 Main St", email="office@acme.test",
        contacts=[
            Contact(name="Jane Buyer", role="Purchasing", email="jane@acme.test", is_primary=True),
            Contact(name="Old Bob", email="bob@acme.test", inactive=True),
        ],
    ))
    CustomerStore.save(Customer(name="Metal Supply", customer_code="MS", email="sales@metal.test",
                                is_customer=False, is_supplier=True))
    CustomerStore.save(Customer(name="Acme Closed", customer_code="ACX", inactive=True))


def test_contacts_match_companies_or_people_and_omit_addresses(schedule_database):
    _save_contacts()
    by_person = query_contacts(schedule_database, Access(), {"name": " JANE "})
    assert [company["company"] for company in by_person["companies"]] == ["Acme Tooling"]
    acme = by_person["companies"][0]
    assert acme["email"] == "office@acme.test" and "street_address" not in json.dumps(acme)
    assert [(person["name"], person["email"], person["is_primary"]) for person in acme["contacts"]] == [
        ("Jane Buyer", "jane@acme.test", True),
    ]
    assert [company["company"] for company in query_contacts(
        schedule_database, Access(), {"name": "acme"})["companies"]] == ["Acme Tooling"]
    everything = query_contacts(schedule_database, Access(), {"name": "acme", "include_inactive": True})
    assert [company["company"] for company in everything["companies"]] == ["Acme Closed", "Acme Tooling"]
    assert len(everything["companies"][1]["contacts"]) == 2
    assert query_contacts(schedule_database, Access(), {"name": "m", "kind": "supplier"})["companies"][0][
        "email"] == "sales@metal.test"
    assert query_contacts(schedule_database, Access(), {"name": "metal", "kind": "customer"})["companies"] == []
    for bad in ({}, {"name": ""}, {"name": "a", "kind": "staff"}, {"name": "a", "sql": "1"}):
        with pytest.raises(ValueError):
            query_contacts(schedule_database, Access(), bad)
    with pytest.raises(PermissionError):
        query_contacts(schedule_database, Access(permissions=frozenset({"master_schedule"})), {"name": "acme"})


def test_contact_identities_resolve_codes_without_reading_people_or_financial_details(schedule_database):
    _save_contacts()
    with open_connection(schedule_database) as connection:
        connection.execute("DROP TABLE customer_contacts")
        connection.execute("DELETE FROM schema_migrations WHERE module='customer_registry'")
    query = {"name": " acm ", "kind": "customer", "include_inactive": True, "identities_only": True}
    result = query_contacts(schedule_database, Access(), query)
    assert result["resolution"] == {"status": "resolved", "customer": "Acme Tooling"}
    assert result["companies"][0] == {
        "company": "Acme Tooling", "contact_code": "ACM", "inactive": False, "match": "code",
    }
    assert "email" not in json.dumps(result) and "phone" not in json.dumps(result)
    inactive = query_contacts(schedule_database, Access(), {**query, "name": "ACX"})
    assert inactive["resolution"]["customer"] == "Acme Closed" and inactive["companies"][0]["inactive"]
    with open_connection(schedule_database) as connection:
        assert connection.execute("SELECT 1 FROM schema_migrations WHERE module='customer_registry'").fetchone() is None


def test_contact_identities_never_guess_partial_initials_or_duplicate_names(schedule_database):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    _save_contacts()
    query = {"name": "acme", "kind": "customer", "include_inactive": True, "identities_only": True}
    assert query_contacts(schedule_database, Access(), query)["resolution"]["status"] == "ambiguous"
    initials = query_contacts(schedule_database, Access(), {**query, "name": "AT"})
    assert initials["resolution"]["status"] == "ambiguous"
    assert initials["companies"][0]["company"] == "Acme Tooling"
    similar = query_contacts(schedule_database, Access(), {**query, "name": "Acme Toolng"})
    assert similar["resolution"]["status"] == "ambiguous"
    assert [(company["company"], company["match"]) for company in similar["companies"]] == [
        ("Acme Tooling", "similar"),
    ]
    missing = query_contacts(schedule_database, Access(), {**query, "name": "unknown"})
    assert missing["resolution"] == {"status": "not_found", "customer": None}
    CustomerStore.save(Customer(name="Acme Tooling", customer_code="OTHER"))
    duplicate = query_contacts(schedule_database, Access(), {**query, "name": "ACM"})
    assert duplicate["resolution"]["status"] == "ambiguous"
    assert {company["contact_code"] for company in duplicate["companies"]} >= {"ACM", "OTHER"}
    with pytest.raises(PermissionError):
        query_contacts(schedule_database, Access(permissions=frozenset({"master_schedule"})), query)
    with pytest.raises(ValueError):
        query_contacts(schedule_database, Access(), {**query, "identities_only": "yes"})


def test_contact_identities_handle_duplicate_codes_and_spelling_threshold(schedule_database):
    from customer_registry.customer_model import Customer
    from customer_registry.persistence import CustomerStore

    _save_contacts()
    CustomerStore.save(Customer(name="Alpine Works", customer_code="ACM"))
    CustomerStore.save(Customer(name="Acme Robot", customer_code="ARB"))
    query = {"kind": "customer", "include_inactive": True, "identities_only": True}
    duplicate = query_contacts(schedule_database, Access(), {**query, "name": "ACM"})
    assert duplicate["resolution"]["status"] == "ambiguous"
    assert {company["company"] for company in duplicate["companies"]} >= {"Acme Tooling", "Alpine Works"}
    at_threshold = query_contacts(schedule_database, Access(), {**query, "name": "Acme Robox"})
    assert at_threshold["resolution"]["status"] == "ambiguous"
    assert at_threshold["companies"][0]["company"] == "Acme Robot"
    below_threshold = query_contacts(schedule_database, Access(), {**query, "name": "Acme Rxxot"})
    assert below_threshold["resolution"]["status"] == "not_found"


def test_saved_document_needs_one_customer_and_reports_missing_pdfs(schedule_database):
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    old = Quote(customer="Acme Tooling", quote_number="Q-7", part_number="P1", revision="A")
    QuoteStore.save(old)
    newer = Quote(customer="Acme Tooling", quote_number="Q-7", part_number="P2", revision="A")
    QuoteStore.save(newer)
    QuoteStore.save(Quote(customer="Other Co", quote_number="q-7", part_number="P3", revision="A"))
    shown = []

    def show(request):
        shown.append(request)
        return {"found": True, "file_name": "QUOTE Q-7.pdf", "path": "C:/ERP/QUOTE Q-7.pdf", "other_copies": 0}

    with pytest.raises(ValueError, match="more than one customer"):
        show_saved_document(schedule_database, Access(), {"kind": "quote", "number": "Q-7"}, show)
    request = {"kind": "quote", "number": "q-7", "customer": "acme tooling"}
    result = show_saved_document(schedule_database, Access(), request, show)
    assert shown == [{"kind": "quote", "record_id": newer.entity_id}]
    assert result["found"] and result["customer"] == "Acme Tooling" and result["path"].endswith("QUOTE Q-7.pdf")

    missing = show_saved_document(schedule_database, Access(), request,
                                  lambda _request: {"found": False, "file_name": "QUOTE Q-7.pdf"})
    assert not missing["found"] and "generate it first" in missing["next_step"]
    for bad in ({"kind": "quote"}, {"kind": "receipt", "number": "1"}, {"kind": "invoice", "number": "Q-7"}):
        with pytest.raises(ValueError):
            show_saved_document(schedule_database, Access(), bad, show)
    with pytest.raises(PermissionError):
        show_saved_document(schedule_database, Access(permissions=frozenset({"master_schedule"})), request, show)


def test_contact_and_document_routes_are_authenticated_and_advertised(schedule_database):
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    _save_contacts()
    QuoteStore.save(Quote(customer="Acme Tooling", quote_number="Q-8"))
    server = AgentApiServer(schedule_database, Access(),
                            show_document=lambda _request: {"found": True, "file_name": "QUOTE Q-8.pdf"})
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/contacts/query", {"name": "acme"})
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert {"contacts.query", "documents.show"} <= set(paired["capabilities"])
        _, contacts = _post(server, "/v1/contacts/query", {"name": "acme"}, paired["access_token"])
        assert contacts["companies"][0]["contacts"][0]["email"] == "jane@acme.test"
        _, document = _post(server, "/v1/documents/show", {"kind": "quote", "number": "Q-8"}, paired["access_token"])
        assert document["shown_in_file_explorer"] and document["file_name"] == "QUOTE Q-8.pdf"
    finally:
        server.stop()


def _document_folder_records(path):
    """Saved part, POs, contacts and jobs: one job on 9002 line 1, two on release 1's line."""
    _plan_orders()
    _save_contacts()
    with open_connection(path) as connection:
        orders = {
            (row["po_number"], row["release_number"]): (row["id"], row["line_id"])
            for row in connection.execute(
                "SELECT po.id, po.po_number, po.release_number, li.id AS line_id FROM purchase_orders po "
                "JOIN purchase_order_line_items li ON li.purchase_order_id = po.id AND li.position = 0"
            )
        }
        for job_id, key, created in (("job-9002", ("9002", 0), "1"), ("job-r1a", ("9001", 1), "1"),
                                     ("job-r1b", ("9001", 1), "2")):
            order_id, line_id = orders[key]
            connection.execute(
                "INSERT INTO jobs (id, purchase_order_id, purchase_order_line_item_id, part_number, revision, "
                "quantity, due_date, customer, po_number, status, created_at, updated_at) "
                "VALUES (?, ?, ?, 'SAW-100', 'B', 4, '2026-12-20', 'Sampleton', ?, 'Open', ?, ?)",
                (job_id, order_id, line_id, key[0], created, created),
            )
        customer_id = connection.execute("SELECT id FROM customers WHERE customer_code = 'ACM'").fetchone()[0]
    return orders, customer_id


def _listed_folder(request):
    return {"found": True, "folder": "C:/ERP/folder", "truncated": False, "other_record_folders": [],
            "files": [{"path": "DRAWINGS/print.pdf", "modified": None, "size": 4, "openable": True}]}


def test_document_folders_resolve_parts_pos_jobs_and_contacts_without_guessing(schedule_database):
    orders, customer_id = _document_folder_records(schedule_database)
    build_ref = PartBuildStore.list_summaries()[0]["id"]
    listed = []

    def list_documents(request):
        listed.append(request)
        return _listed_folder(request)

    def resolve(request, access=Access()):
        list_record_documents(schedule_database, access, request, list_documents)
        return listed[-1]

    part = {"kind": "part", "build_ref": build_ref, "part_number": "SAW-100", "revision": "B", "customer": "Sampleton"}
    assert resolve({**part, "subfolder": " DRAWINGS "}) == {
        "record_type": "part_build", "record_id": build_ref, "subfolder": "DRAWINGS",
    }
    assert resolve({"kind": "po", "number": "9001", "release_number": 2})["record_id"] == orders["9001", 2][0]
    assert resolve({"kind": "po", "number": "9001"})["record_id"] == orders["9001", 0][0]
    assert resolve({"kind": "job", "number": "9002", "line_number": 1})["record_id"] == "job-9002"
    assert resolve({"kind": "job", "number": "9001", "job_ref": "job-r1b"})["record_id"] == "job-r1b"
    assert resolve({"kind": "customer", "customer": "acm"}) == {
        "record_type": "customer", "record_id": customer_id, "subfolder": "",
    }
    result = list_record_documents(schedule_database, Access(), {"kind": "customer", "customer": "Acme Tooling"},
                                   list_documents)
    assert (result["customer"], result["contact_code"], result["folder_found"]) == ("Acme Tooling", "ACM", True)
    assert result["files"][0]["path"] == "DRAWINGS/print.pdf"

    for request, message in (
        ({"kind": "job", "number": "9001", "release_number": 1}, "2 saved jobs.*job_ref job-r1a.*job_ref job-r1b"),
        ({"kind": "job", "number": "9002", "line_number": 2}, "no saved job yet"),
        ({"kind": "job", "number": "9002", "job_ref": "job-r1a"}, "No saved job with that job_ref"),
        ({"kind": "job", "number": "9001", "job_ref": "job-r1a", "line_number": 1}, "With job_ref"),
        ({"kind": "customer", "customer": "acme"}, "No single Contact Registry company.*Acme Tooling \\(ACM\\)"),
        ({**part, "revision": "A"}, "do not match"),
        ({"kind": "employee", "number": "1"}, "kind must be one of"),
        ({"kind": "customer", "customer": "ACM", "subfolder": 5}, "subfolder must be"),
        ({"kind": "customer", "customer": "ACM", "path": "a.pdf"}, "only customer"),
    ):
        with pytest.raises(ValueError, match=message):
            resolve(request)
    limited = Access(permissions=frozenset({"master_schedule"}))
    for request in (part, {"kind": "po", "number": "9002"}, {"kind": "job", "number": "9002", "line_number": 1},
                    {"kind": "job", "number": "9001", "job_ref": "job-r1a"}, {"kind": "customer", "customer": "ACM"}):
        with pytest.raises(PermissionError):
            resolve(request, limited)

    missing = list_record_documents(schedule_database, Access(), {"kind": "po", "number": "9002"},
                                    lambda _request: {"found": False})
    assert not missing["folder_found"] and missing["files"] == [] and "no document folder yet" in missing["next_step"]


def test_document_routes_list_and_open_listed_files_and_are_authenticated(schedule_database, erp_server):
    from erp_api.client import ApiClient

    _document_folder_records(schedule_database)
    opened = []

    def open_document(request):
        opened.append(request)
        return {"file_name": "print.pdf", "path": "DRAWINGS/print.pdf"}

    request = {"kind": "job", "number": "9002", "line_number": 1}
    remote = RemoteAgentReads(ApiClient(erp_server.base_url, erp_server.token))
    assert remote.read("resolve_document_folder", Access(), request)["action"] == {
        "record_type": "job", "record_id": "job-9002",
    }
    server = AgentApiServer(schedule_database, Access(), list_documents=_listed_folder, open_document=open_document)
    try:
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/documents/list", request)
        assert error.value.code == 401
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        assert {"documents.list", "documents.open"} <= set(paired["capabilities"])
        token = paired["access_token"]
        _, listing = _post(server, "/v1/documents/list", request, token)
        assert listing["line_number"] == 1 and listing["files"][0]["openable"]
        _, result = _post(server, "/v1/documents/open", {**request, "path": "DRAWINGS/print.pdf"}, token)
        assert result["opened"] and result["file_name"] == "print.pdf"
        assert opened == [{"record_type": "job", "record_id": "job-9002", "path": "DRAWINGS/print.pdf"}]
        with pytest.raises(HTTPError) as missing_path:
            _post(server, "/v1/documents/open", request, token)
        assert missing_path.value.code == 400 and len(opened) == 1
    finally:
        server.stop()


def test_disconnect_and_idle_expiry_revoke_the_session(schedule_database):
    now = [0.0]
    server = AgentApiServer(schedule_database, Access(), clock=lambda: now[0])
    try:
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        _post(server, "/v1/disconnect", {}, paired["access_token"])
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/jobs/query", {"filters": {}}, paired["access_token"])
        assert error.value.code == 401

        server.stop()
    finally:
        server.stop()

    now[0] = 0.0
    server = AgentApiServer(schedule_database, Access(), clock=lambda: now[0])
    try:
        _, paired = _post(server, "/v1/pair", {"code": server.pairing_code})
        now[0] = SESSION_IDLE_SECONDS + 1
        with pytest.raises(HTTPError) as error:
            _post(server, "/v1/jobs/query", {"filters": {}}, paired["access_token"])
        assert error.value.code == 401
    finally:
        server.stop()


def test_pairing_is_available_only_until_the_code_is_used_or_expires(schedule_database):
    from master_schedule.agent_api import PAIRING_TTL_SECONDS

    now = [0.0]
    expiring = AgentApiServer(schedule_database, Access(), clock=lambda: now[0])
    used = AgentApiServer(schedule_database, Access(), clock=lambda: now[0])
    try:
        assert expiring.pairing_available and used.pairing_available
        used._pair({"code": used.pairing_code})
        assert not used.pairing_available
        now[0] = PAIRING_TTL_SECONDS + 1
        # The expired code is still displayed until someone tries it, but it can no longer pair.
        assert expiring.pairing_code and not expiring.pairing_available
    finally:
        expiring.stop()
        used.stop()


def test_pairing_permission_is_checked_before_server_starts(schedule_database):
    access = Access(permissions=frozenset({"job_traveler"}))
    with pytest.raises(PermissionError, match="Master Schedule"):
        AgentApiServer(schedule_database, access)


def test_server_stops_and_does_not_accept_new_connections(schedule_database):
    server = AgentApiServer(schedule_database, Access())
    endpoint = f"http://127.0.0.1:{server.port}/v1/pair"
    server.stop()
    request = Request(
        endpoint,
        data=b'{"code":"unused"}',
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with pytest.raises(URLError):
        urlopen(request, timeout=3)
