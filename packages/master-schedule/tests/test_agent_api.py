import json
from datetime import date, timedelta
import shutil
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

from master_front_end.__main__ import _prepare_database
from master_front_end.access import Access
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common.database import configure_database, create_database_file, open_connection

from master_schedule.persistence import ensure_schema
from master_schedule.agent_api import (
    AgentApiServer, CAPABILITIES, SESSION_IDLE_SECONDS, add_material_plan_lines, open_erp_module, open_part_build,
    open_saved_record, propose_part_step_edit, query_contacts, query_crystal_ball_parts, query_jobs, query_ordered_together,
    query_part_operations, show_crystal_ball_parts, show_saved_document,
)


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


def test_crystal_ball_part_numbers_match_projections_without_prices(schedule_database):
    from crystal_ball.persistence import CrystalBallStore

    _save_orders_together()
    CrystalBallStore.set_stock("Sampleton", "SAW-100", "A", 1, date(2026, 11, 30))
    CrystalBallStore.set_history("Sampleton", "SAW-100", "A", 2023, 10, 999.0)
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
    assert result["not_found"] == [{"part_number": "NOPE"}] and "999" not in json.dumps(result)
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


def _save_plan_lines(request):
    from material_planner.persistence import add_order_lines_to_plan, weekly_plan_name

    return add_order_lines_to_plan(
        weekly_plan_name(request["week_of"]), request["line_refs"],
        material=request["material"], notes=request["notes"],
    )


def test_plan_lines_resolve_open_po_lines_and_save_this_weeks_plan(schedule_database):
    from material_planner.persistence import MaterialPlanStore

    _plan_orders()
    week = lambda: date(2026, 12, 4)  # noqa: E731
    for line, message in (
        ({"po_number": "9001", "part_number": "saw-100", "revision": "b"}, "more than one open line"),
        ({"po_number": "9002", "part_number": "OTHER", "revision": "A"}, "is closed"),
        ({"po_number": "9001", "part_number": "BLANKET-ONLY", "revision": "A"}, "blanket balances"),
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
