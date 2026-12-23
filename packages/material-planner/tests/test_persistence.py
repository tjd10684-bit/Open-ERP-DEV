import sqlite3
from datetime import date

import pytest

from material_certificates.persistence import Certificate, CertificateStore
from material_planner.model import MaterialPlan, PlanLine, material_totals
from material_planner.persistence import (
    MaterialPlanStore, add_order_lines_to_plan, check_order_can_be_added, ensure_schema, lines_from_purchase_order,
    part_builder_stock, refresh_from_part_builder, weekly_plan_name,
)
from po_builder.persistence import PurchaseOrderStore
from qms_common import database
from qms_common.database_targets import PostgreSQLTarget


def summary(order):
    return next(row for row in PurchaseOrderStore.list_summaries() if row["id"] == order.entity_id)


def test_setup_uses_the_sql_of_the_database_it_is_given(tmp_path, monkeypatch):
    # The server move tool holds a SQLite copy while a PostgreSQL database is this account's default.
    monkeypatch.setattr(database, "_database_path", PostgreSQLTarget("db.example.test", "open_erp", "open_erp_app"))
    path = database.create_database_file(tmp_path / "copy.sqlite3")
    with database.open_connection(path) as connection:
        ensure_schema(connection)
        key = [row["name"] for row in connection.execute("PRAGMA table_info(material_planner_part_materials)")
               if row["pk"]]

    assert key == ["part_number", "revision"]


def test_import_reads_part_builder_bar_stock_and_skips_closed_lines(orders):
    blanket, _, standard = orders
    lines = {line.part_number: line for line in lines_from_purchase_order(blanket.entity_id)}
    assert lines["SHORT"].max_cut_in == 0.85 and lines["SHORT"].bar_length_in == 72
    assert lines["SHORT"].source == "Blanket PO 78511" and lines["SHORT"].part_build_id
    assert lines["SHORT"].source_line_id == blanket.line_items[0].entity_id
    assert lines["SHORT"].stock_note == "MMC SHORT >> 6FT"
    assert lines["SHORT"].stock_description == "316L STAINLESS STEEL 3/4 SQ"
    assert "used the first" in lines["LONG"].note and lines["LONG"].max_cut_in == 1.4
    assert lines["NOBUILD"].problems() == ["Max cut missing", "Bar length missing"]
    assert "No Part Builder record" in lines["NOBUILD"].note
    PurchaseOrderStore.set_line_closed(standard.line_items[0].entity_id, True)
    assert [line.part_number for line in lines_from_purchase_order(standard.entity_id)] == ["SHORT"]


def test_part_builder_stock_reads_lengths_and_note_after_purchase_stock(selected_database, save_build):
    build_id = save_build("ODD", 2.5, bar_ft=12, bar_in=3, stock_note="MMC 9083K24 >> 12FT >> 128.40")
    assert part_builder_stock("x", "odd", "a") == (
        2.5, 147.0, build_id, "", "316L STAINLESS STEEL 3/4 SQ", "MMC 9083K24 >> 12FT >> 128.40",
    )


@pytest.mark.parametrize("steps,expected", [
    ([("Purchase Material", "BRASS 1/2 RD"), ("", "ONLINE METALS >> 12FT")], ("BRASS 1/2 RD", "ONLINE METALS >> 12FT")),
    ([("Purchase Stock", "STEEL"), ("Saw Cut", "CUT TO 1")], ("STEEL", "")),
    ([("Purchase Stock", "STEEL")], ("STEEL", "")),
    ([("Mill", "MILL"), ("", "note")], ("", "")),
])
def test_stock_note_is_only_the_note_line_directly_after_purchase_stock(selected_database, steps, expected):
    from part_builder.part_model import OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    PartBuildStore.save(PartBuild(part_number="N", revision="A", operation_lines=[
        OperationLine(op_type=op_type, description=description) for op_type, description in steps
    ]))
    stock = part_builder_stock("", "N", "A")
    assert (stock.stock_description, stock.stock_note) == expected
    assert "No bar stock entry" in stock.note


def test_refresh_from_part_builder_picks_up_saved_changes(orders, save_build):
    from part_builder.persistence import PartBuildStore

    blanket, _, _ = orders
    lines = {line.part_number: line for line in lines_from_purchase_order(blanket.entity_id)}
    short, missing = lines["SHORT"], lines["NOBUILD"]
    assert not refresh_from_part_builder(short)

    build = PartBuildStore.load(short.part_build_id)
    build.expense_lines[0].cut_length_in = 0.9
    build.operation_lines[1].description = "MMC 89075K17 >> 6FT"
    PartBuildStore.save(build)
    assert refresh_from_part_builder(short)
    assert (short.max_cut_in, short.stock_note) == (0.9, "MMC 89075K17 >> 6FT")

    missing.max_cut_in, missing.bar_length_in = 1.0, 72.0
    assert refresh_from_part_builder(missing) and missing.note == ""
    assert (missing.max_cut_in, missing.part_build_id) == (1.0, "")
    build_id = save_build("NOBUILD", 2.0, bar_ft=12)
    assert refresh_from_part_builder(missing)
    assert (missing.max_cut_in, missing.bar_length_in, missing.part_build_id) == (2.0, 144.0, build_id)
    assert missing.stock_note == "MMC NOBUILD >> 6FT"

    short.part_build_id = "deleted-build"
    assert refresh_from_part_builder(short) and short.part_build_id == build.entity_id


def test_stock_note_follows_the_operation_the_bar_stock_is_linked_to(selected_database):
    from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
    from part_builder.persistence import PartBuildStore

    steps = [
        OperationLine(op_type="Purchase Component", description='316L STAINLESS STEEL 3/4" SQ'),
        OperationLine(description="MMC 89075K17 >> 6FT >> 171.02"),
        OperationLine(op_type="Saw Cut", description="CUT TO 1.300 - 1.400"),
    ]
    stock = ExpenseLine(name="Op1 - Purchase Component", stock_kind="bar", bar_length_ft=6, cut_length_in=1.4,
                        linked_operation_id=steps[0].entity_id)
    PartBuildStore.save(PartBuild(part_number="SMT520890", customer="SAMPLETON MATERIALS",
                                  operation_lines=steps, expense_lines=[stock]))
    result = part_builder_stock("SAMPLETON MATERIALS", "SMT520890", "")
    assert result[:2] == (1.4, 72.0)
    assert (result.stock_description, result.stock_note) == (
        '316L STAINLESS STEEL 3/4" SQ', "MMC 89075K17 >> 6FT >> 171.02",
    )


def test_blanket_and_its_release_cannot_both_be_planned(orders):
    blanket, release, standard = orders
    plan = MaterialPlan(lines=lines_from_purchase_order(blanket.entity_id))
    with pytest.raises(ValueError, match="already in this plan"):
        check_order_can_be_added(plan, summary(blanket))
    with pytest.raises(ValueError, match="count its parts twice"):
        check_order_can_be_added(plan, summary(release))
    check_order_can_be_added(plan, summary(standard))
    released = MaterialPlan(lines=lines_from_purchase_order(release.entity_id))
    with pytest.raises(ValueError, match="count those parts twice"):
        check_order_can_be_added(released, summary(blanket))


def test_weekly_plan_name_uses_the_iso_week_and_year():
    assert weekly_plan_name(date(2026, 12, 4)) == "2026-49 Material List"
    assert weekly_plan_name(date(2027, 1, 1)) == "2026-53 Material List"
    assert weekly_plan_name(date(2027, 1, 5)) == "2027-01 Material List"


def test_adding_order_lines_skips_a_release_of_a_planned_blanket(orders):
    blanket, release, standard = orders
    plan = MaterialPlan(name="2026-49 Material List", lines=lines_from_purchase_order(blanket.entity_id))
    MaterialPlanStore.save(plan)
    result = add_order_lines_to_plan("2026-49 material list", [
        (release.entity_id, release.line_items[0].entity_id),
        (standard.entity_id, standard.line_items[1].entity_id),
    ])
    assert result["saved"] and not result["created"] and result["plan_id"] == plan.entity_id
    assert [line.part_number for line in result["added"]] == ["SHORT"]
    assert "count its parts twice" in result["skipped"][0]["reason"]
    assert len(MaterialPlanStore.load(plan.entity_id).lines) == 4


def test_save_load_remembers_materials_and_cascades_delete(orders):
    blanket, _, standard = orders
    plan = MaterialPlan(name="78511", notes="first", lines=lines_from_purchase_order(blanket.entity_id))
    plan.lines[0].material = "1018 CRS 1/2 RD"
    plan.lines[1].material = "1018 crs 1/2 rd"
    MaterialPlanStore.save(plan)
    assert MaterialPlanStore.load(plan.entity_id) == plan
    row = MaterialPlanStore.list_summaries()[0]
    assert (row["name"], row["line_count"], row["quantity"], row["sources"]) == ("78511", 3, 154, "Blanket PO 78511")
    assert [item.casefold() for item in MaterialPlanStore.material_suggestions()] == ["1018 crs 1/2 rd"]
    assert MaterialPlanStore.remembered_material("short", "a") == "1018 CRS 1/2 RD"
    prefilled = {line.part_number: line.material for line in lines_from_purchase_order(standard.entity_id)}
    assert prefilled == {"LONG": "1018 crs 1/2 rd", "SHORT": "1018 CRS 1/2 RD"}
    plan.name = "Renamed"
    plan.lines.pop()
    MaterialPlanStore.save(plan)
    assert len(MaterialPlanStore.load(plan.entity_id).lines) == 2
    MaterialPlanStore.delete(plan.entity_id)
    assert MaterialPlanStore.list_summaries() == []
    with pytest.raises(ValueError):
        MaterialPlanStore.load(plan.entity_id)
    with sqlite3.connect(database.get_database_path()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM material_plan_lines").fetchone()[0] == 0
    assert MaterialPlanStore.remembered_material("SHORT", "A") == "1018 CRS 1/2 RD"


def test_save_validates_name_and_certificate(selected_database, tmp_path):
    line = PlanLine(part_number="P", quantity=1, max_cut_in=1, bar_length_in=72, certificate_id="missing")
    with pytest.raises(ValueError, match="name"):
        MaterialPlanStore.save(MaterialPlan(lines=[line]))
    with pytest.raises(ValueError, match="certificate"):
        MaterialPlanStore.save(MaterialPlan(name="Plan", lines=[line]))
    assert MaterialPlanStore.list_summaries() == []
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"%PDF test")
    record, _ = CertificateStore.register(Certificate(cert_number="C-1"), source)
    line.certificate_id = record.entity_id
    MaterialPlanStore.save(MaterialPlan(name="Plan", lines=[line]))
    with pytest.raises(database.DatabaseError):
        with database.open_connection() as connection:
            connection.execute("DELETE FROM material_certificates WHERE id = ?", (record.entity_id,))


def test_live_style_blanket_totals(orders):
    blanket, _, _ = orders
    lines = [line for line in lines_from_purchase_order(blanket.entity_id) if not line.problems()]
    for line in lines:
        line.material = "316L 3/4 SQ"
    totals = material_totals(lines)
    assert [(total.quantity, total.bars) for total in totals] == [(144, 3)]


def test_version_one_plan_table_gains_stock_columns(selected_database):
    with sqlite3.connect(database.get_database_path()) as connection:
        connection.executescript(
            "CREATE TABLE material_plan_lines (id TEXT PRIMARY KEY, plan_id TEXT, position INTEGER,"
            " part_number TEXT, revision TEXT, customer TEXT, quantity INTEGER, max_cut_in REAL,"
            " bar_length_in REAL, material TEXT, certificate_id TEXT, source TEXT, source_order_id TEXT,"
            " source_line_id TEXT, part_build_id TEXT, note TEXT);"
        )
    plan = MaterialPlan(name="Old", lines=[PlanLine(part_number="P", stock_note="MMC 1")])
    MaterialPlanStore.save(plan)
    assert MaterialPlanStore.load(plan.entity_id).lines[0].stock_note == "MMC 1"


def test_bar_overrides_save_and_load_with_the_plan(selected_database):
    plan = MaterialPlan(name="Bulk", lines=[PlanLine(part_number="P", material="316L 3/4 SQ", bar_length_in=72)],
                        bar_overrides={"316l 3/4 sq": 144, "unused": 96})
    MaterialPlanStore.save(plan)
    assert MaterialPlanStore.load(plan.entity_id).bar_overrides == {"316l 3/4 sq": 144.0}
    plan.bar_overrides.clear()
    MaterialPlanStore.save(plan)
    assert MaterialPlanStore.load(plan.entity_id).bar_overrides == {}
    MaterialPlanStore.delete(plan.entity_id)
    with sqlite3.connect(database.get_database_path()) as connection:
        assert connection.execute("SELECT COUNT(*) FROM material_plan_bar_overrides").fetchone() == (0,)
