from dataclasses import replace
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from inspection_front_end.document_folders import find_inspection_job, inspection_line_id
from inspection_front_end.modules.excel_storage import (
    Characteristic, InspectionPlan, Part, Measurement, create_plan_workbook, create_workbook, file_signature,
    load_workbook_data, save_plan_workbook, save_workbook_data,
)
from inspection_front_end.modules.general_inspection import get_inspection_filename
from inspection_front_end.traveler_jobs import (
    PLAN_NEEDED, adopt_waiting_plan, fill_waiting_jobs, sync_traveler_inspection, update_production_counts,
)
from job_traveler.traveler_factory import build_job_and_traveler
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import PartBuild, OperationLine
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database, document_store
from qms_common.document_store import INSPECTION_PLAN_FOLDER
from qms_common.inspection_documents import ProductionCounts


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    db = database.create_database_file(tmp_path / "test.sqlite3")
    monkeypatch.setattr(database, "_database_path", db)
    root = document_store.setup_document_root(tmp_path / "Documents", database_path=db)
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    build = PartBuild(part_number="P-1", revision="A", customer="Example",
                      operation_lines=[OperationLine(op_type="Inspect")])
    PartBuildStore.save(build)
    order = PurchaseOrder(po_number="123", customer="Example")
    order.add_line_item("P-1", "A", 5, "2026-12-01", build.entity_id)
    PurchaseOrderStore.save(order)
    job, traveler = build_job_and_traveler(
        build, 5, "2026-12-01", "Example", order.po_number, order.entity_id, order.line_items[0].entity_id,
    )
    folder = ensure_part_build_folder(root, build)
    plan = InspectionPlan(part_number="P-1", revision="A", customer="Example",
                          characteristics=[Characteristic(balloon=1, nominal=1, plus_tolerance=.01)])
    return job, traveler, folder, plan, order


def test_missing_plan_creates_a_waiting_job_that_takes_the_plan_once_saved(setup):
    job, traveler, folder, plan, order = setup
    plan_file = folder / get_inspection_filename("A")
    create_plan_workbook(plan_file, replace(plan, characteristics=[]))
    path, note = sync_traveler_inspection(job, traveler)
    assert note.startswith(PLAN_NEEDED) and "created without a plan" in note
    waiting = load_workbook_data(path)
    assert not waiting.plan.characteristics and waiting.plan.customer == "Example"
    assert (waiting.batch.po_number, waiting.batch.expected_quantity) == ("123", 5)
    assert inspection_line_id(path) == job.purchase_order_line_item_id

    again, note = sync_traveler_inspection(job, traveler)
    assert again == path and note.startswith(PLAN_NEEDED)
    save_plan_workbook(plan_file, plan)
    again, note = sync_traveler_inspection(job, traveler)
    assert again == path and note == "Inspection job updated; the saved inspection plan was added."
    assert [item.balloon for item in load_workbook_data(path).plan.characteristics] == [1]
    assert inspection_line_id(path) == job.purchase_order_line_item_id


def test_saved_plan_fills_only_jobs_still_waiting_for_one(setup):
    job, traveler, folder, plan, _order = setup
    waiting, _ = sync_traveler_inspection(job, traveler)
    planned = folder / "P-1 INSPECTION PO 999.xlsx"
    workbook = load_workbook_data(waiting)
    workbook.plan = replace(plan, characteristics=[Characteristic(balloon=7, nominal=2, plus_tolerance=.1)])
    create_workbook(planned, workbook)
    before = planned.read_bytes()

    filled, problems = fill_waiting_jobs(folder / "INSPECTION PLAN", plan)
    assert filled == [waiting] and not problems
    assert [item.balloon for item in load_workbook_data(waiting).plan.characteristics] == [1]
    assert planned.read_bytes() == before
    assert fill_waiting_jobs(folder, plan) == ([], [])


def test_plan_adoption_preserves_counts_saved_while_the_replacement_is_staged(setup, monkeypatch):
    job, traveler, folder, plan, _ = setup
    path, _ = sync_traveler_inspection(job, traveler)
    original_save = Workbook.save

    def save_with_concurrent_count(workbook, target):
        original_save(workbook, target)
        monkeypatch.setattr(Workbook, "save", original_save)
        update_production_counts(path, ProductionCounts(5), expected_signature=file_signature(path))

    monkeypatch.setattr(Workbook, "save", save_with_concurrent_count)
    filled, problems = fill_waiting_jobs(folder, plan)
    assert not filled and len(problems) == 1 and "workbook changed" in problems[0]
    waiting = load_workbook_data(path)
    assert waiting.batch.parts_cut == 5 and not waiting.plan.characteristics
    assert set(folder.glob("*.xlsx")) == {path}

    workbook = load_workbook(path)
    workbook["Batch"]["M2"] = "Operator note"
    workbook.save(path)
    workbook.close()
    assert fill_waiting_jobs(folder, plan) == ([path], [])
    assert load_workbook_data(path).batch.parts_cut == 5
    workbook = load_workbook(path)
    assert workbook["Batch"]["M2"].value == "Operator note"
    workbook.close()


def test_plan_adoption_reports_damaged_files_and_continues_with_later_jobs(setup):
    job, traveler, folder, plan, _ = setup
    waiting, _ = sync_traveler_inspection(job, traveler)
    incomplete = create_plan_workbook(folder / "A INSPECTION PO 1.xlsx", plan)
    broken = folder / "B INSPECTION PO 2.xlsx"
    broken.write_bytes(b"not a workbook")
    missing_entry = folder / "C INSPECTION PO 3.xlsx"
    with ZipFile(missing_entry, "w") as archive:
        archive.writestr("other.xml", "<other/>")
    invalid_xml = folder / "D INSPECTION PO 4.xlsx"
    with ZipFile(invalid_xml, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types>")
    filled, problems = fill_waiting_jobs(folder, plan)
    assert filled == [waiting]
    assert [problem.split(":")[0] for problem in problems] == [
        incomplete.name, broken.name, missing_entry.name, invalid_xml.name,
    ]
    assert load_workbook_data(waiting).plan.characteristics[0].balloon == 1


def test_opening_a_waiting_job_adds_the_plan_saved_since(setup):
    job, traveler, folder, plan, _order = setup
    path, _ = sync_traveler_inspection(job, traveler)
    assert not adopt_waiting_plan(path)
    create_plan_workbook(folder / INSPECTION_PLAN_FOLDER / get_inspection_filename("A"), plan)
    assert adopt_waiting_plan(path)
    assert [item.balloon for item in load_workbook_data(path).plan.characteristics] == [1]
    assert not adopt_waiting_plan(path)


def test_unchanged_traveler_update_does_not_rewrite_inspection(setup):
    job, traveler, folder, plan, _order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    before_bytes, before_mtime = path.read_bytes(), path.stat().st_mtime_ns
    updated, _ = sync_traveler_inspection(job, traveler)
    assert updated == path
    assert path.read_bytes() == before_bytes
    assert path.stat().st_mtime_ns == before_mtime


def test_new_inspection_never_replaces_or_removes_a_competing_file(setup, monkeypatch):
    from inspection_front_end import traveler_jobs

    job, traveler, folder, plan, _ = setup
    source = create_plan_workbook(folder / get_inspection_filename("A"), plan)
    target = folder / "P-1 INSPECTION PO 123.xlsx"
    create = traveler_jobs.create_workbook

    def concurrent_create(*args, **kwargs):
        result = create(*args, **kwargs)
        target.write_bytes(b"Another writer's file")
        return result

    monkeypatch.setattr(traveler_jobs, "create_workbook", concurrent_create)
    with pytest.raises(FileExistsError, match="already exists"):
        sync_traveler_inspection(job, traveler)
    assert target.read_bytes() == b"Another writer's file"
    assert set(folder.glob("*.xlsx")) == {source, target}


def test_duplicate_check_recognizes_reformatted_link_in_renamed_workbook(setup):
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont

    job, traveler, folder, plan, _ = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    other = folder.parent / "Previous inspection.xlsx"
    path.rename(other)
    link = job.purchase_order_line_item_id
    workbook = load_workbook(other)
    workbook.move_sheet("ERP Link", offset=-1)
    workbook["ERP Link"]["B1"] = CellRichText(link[:4], TextBlock(InlineFont(b=True), link[4:]))
    workbook.save(other)
    workbook.close()
    with pytest.raises(ValueError, match="already has an inspection"):
        sync_traveler_inspection(job, traveler)
    assert not path.exists()


def test_header_update_refuses_changes_during_save(setup, monkeypatch):
    from inspection_front_end import traveler_jobs

    job, traveler, folder, plan, _ = setup
    source = create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)

    def concurrent_edit(file):
        inspection = load_workbook_data(file)
        inspection.batch.inspector = "Another inspector"
        save_workbook_data(file, inspection)
        return inspection

    monkeypatch.setattr(traveler_jobs, "load_workbook_data", concurrent_edit)
    with pytest.raises(ValueError, match="workbook changed"):
        sync_traveler_inspection(replace(job, quantity=8), traveler)
    batch = load_workbook_data(path).batch
    assert batch.inspector == "Another inspector" and batch.expected_quantity == 5
    assert set(folder.glob("*.xlsx")) == {source, path}


def test_production_counts_upgrade_legacy_batch_and_require_unchanged_linked_job(setup):
    job, traveler, folder, plan, _ = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    workbook = load_workbook(path)
    batch = workbook["Batch"]
    del batch.tables["BatchInfo"]
    batch.delete_cols(11, 2)
    workbook.create_sheet("Custom")["A1"] = "=1+2"
    workbook.save(path)
    workbook.close()
    original = path.read_bytes()
    signature = file_signature(path)
    counts = ProductionCounts(6, 4)
    with pytest.raises(ValueError, match="not linked"):
        update_production_counts(path, counts, expected_signature=signature, line_id="other")
    assert path.read_bytes() == original
    update_production_counts(path, counts, expected_signature=signature, line_id=job.purchase_order_line_item_id)
    with pytest.raises(ValueError, match="changed"):
        update_production_counts(path, ProductionCounts(8, 7), expected_signature=signature)
    sync_traveler_inspection(replace(job, quantity=3), traveler)
    assert load_workbook_data(path).batch.counts == (6, 4)
    workbook = load_workbook(path)
    assert workbook["Batch"].tables["BatchInfo"].ref == "A1:L2"
    assert workbook["ERP Link"]["B1"].value == job.purchase_order_line_item_id
    assert workbook["Custom"]["A1"].value == "=1+2"
    workbook.close()


def test_create_then_update_preserves_inspection_and_custom_sheets(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, note = sync_traveler_inspection(job, traveler)
    assert path.name == "P-1 INSPECTION PO 123.xlsx"
    inspection = load_workbook_data(path)
    assert (inspection.batch.po_number, inspection.batch.part_number, inspection.batch.revision,
            inspection.batch.expected_quantity) == ("123", "P-1", "A", 5)
    assert not inspection.batch.inspection_date and not inspection.batch.inspector
    inspection.batch.inspector = "Inspector"
    inspection.parts.append(Part(part_id="part", batch_id=inspection.batch.batch_id, part_sequence=1))
    inspection.measurements.append(Measurement(
        measurement_id="measurement", batch_id=inspection.batch.batch_id, part_id="part",
        balloon=1, final_measurement=1, result="PASS",
    ))
    save_workbook_data(path, inspection)
    workbook = load_workbook(path)
    try:
        workbook.create_sheet("Custom")["A1"] = "Keep this"
        workbook.save(path)
    finally:
        workbook.close()
    # Later plan edits must not change an existing inspection.
    plan.characteristics[0].nominal = 99
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    updated, note = sync_traveler_inspection(replace(job, quantity=9), traveler)
    assert updated == path
    result = load_workbook_data(path)
    assert result.batch.expected_quantity == 9
    assert result.batch.inspector == "Inspector"
    assert result.measurements == inspection.measurements and result.parts == inspection.parts
    assert result.plan == inspection.plan
    workbook = load_workbook(path)
    try:
        assert workbook["Custom"]["A1"].value == "Keep this"
        assert workbook["ERP Link"]["B1"].value == job.purchase_order_line_item_id
    finally:
        workbook.close()
    assert len(list(folder.glob("*INSPECTION PO*.xlsx"))) == 1


def test_same_part_po_different_lines_do_not_share_workbook(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    first, _ = sync_traveler_inspection(job, traveler)
    second, _ = sync_traveler_inspection(replace(job, purchase_order_line_item_id="other-line"), traveler)
    assert second != first
    assert find_inspection_job(folder, "P-1", "A", "123", job.purchase_order_line_item_id) == first
    assert find_inspection_job(folder, "P-1", "A", "123", "other-line") == second


def test_quantity_below_recorded_parts_is_not_applied(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    inspection = load_workbook_data(path)
    inspection.parts = [Part(part_id=str(n), batch_id=inspection.batch.batch_id) for n in range(3)]
    save_workbook_data(path, inspection)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="below"):
        sync_traveler_inspection(replace(job, quantity=2), traveler)
    assert path.read_bytes() == before


def test_legacy_quantity_name_is_found_without_creating_another_workbook(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    legacy = path.with_name("P-1 INSPECTION PO 123 - QTY 5.xlsx")
    path.rename(legacy)
    updated, _ = sync_traveler_inspection(replace(job, quantity=8), traveler)
    assert updated == legacy
    assert load_workbook_data(legacy).batch.expected_quantity == 8
    assert not path.exists()


def test_release_numbers_keep_separate_inspections(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    order.order_type = "Blanket"
    PurchaseOrderStore.save(order)
    paths = []
    for _ in range(2):
        release = PurchaseOrder(po_number=order.po_number, customer=order.customer,
                                order_type="Release", blanket_order_id=order.entity_id)
        release.add_line_item("P-1", "A", 1, "2026-12-01", job.part_build_id)
        PurchaseOrderStore.save(release)
        path, _ = sync_traveler_inspection(replace(
            job, purchase_order_id=release.entity_id,
            purchase_order_line_item_id=release.line_items[0].entity_id, quantity=1,
        ), traveler)
        assert load_workbook_data(path).batch.po_number == release.display_number
        paths.append(path)
    assert [path.name for path in paths] == [
        "P-1 INSPECTION PO 123-R01.xlsx", "P-1 INSPECTION PO 123-R02.xlsx",
    ]


def test_ambiguous_legacy_inspections_fail_without_changing_either(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    second = path.with_name("old QTY 8.xlsx")
    second.write_bytes(path.read_bytes())
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="Multiple inspection jobs"):
        sync_traveler_inspection(replace(job, quantity=8), traveler)
    assert path.read_bytes() == before == second.read_bytes()


def test_changed_revision_does_not_abandon_linked_inspection(setup):
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="part/revision changed"):
        sync_traveler_inspection(replace(job, revision="B"), traveler)
    assert path.read_bytes() == before


def test_header_save_failure_keeps_original_and_cleans_temporary_file(setup, monkeypatch):
    from inspection_front_end import traveler_jobs
    job, traveler, folder, plan, order = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    before = path.read_bytes()
    def deny(*args):
        raise PermissionError("Workbook open in Excel")
    monkeypatch.setattr(traveler_jobs.os, "replace", deny)
    with pytest.raises(PermissionError, match="Excel"):
        sync_traveler_inspection(replace(job, quantity=8), traveler)
    assert path.read_bytes() == before
    assert set(folder.glob("*.xlsx")) == {path, folder / get_inspection_filename("A")}


def test_components_used_by_different_parents_keep_distinct_inspections(setup):
    from inspection_front_end.document_folders import inspection_line_id

    job, traveler, folder, plan, _ = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    first = replace(job, entity_id="component-one", parent_job_id="assembly-one", purchase_order_line_item_id="")
    second = replace(job, entity_id="component-two", parent_job_id="assembly-two", purchase_order_line_item_id="")
    first_path, _ = sync_traveler_inspection(first, traveler)
    second_path, _ = sync_traveler_inspection(second, traveler)
    assert first_path != second_path
    assert inspection_line_id(first_path) == first.entity_id
    assert inspection_line_id(second_path) == second.entity_id
    inspection = load_workbook_data(first_path)
    inspection.parts.append(Part(part_id="part", batch_id=inspection.batch.batch_id, part_sequence=1))
    inspection.measurements.append(Measurement(
        measurement_id="m1", batch_id=inspection.batch.batch_id, part_id="part",
        balloon=1, final_measurement=1, result="PASS",
    ))
    save_workbook_data(first_path, inspection)
    updated, _ = sync_traveler_inspection(replace(first, quantity=9), traveler)
    assert updated == first_path
    assert load_workbook_data(updated).batch.expected_quantity == 9
    assert load_workbook_data(updated).measurements == inspection.measurements
    assert load_workbook_data(second_path).batch.expected_quantity == 5


def test_component_sync_refuses_unlinked_legacy_inspection(setup):
    job, traveler, folder, plan, _ = setup
    create_plan_workbook(folder / get_inspection_filename("A"), plan)
    path, _ = sync_traveler_inspection(job, traveler)
    workbook = load_workbook(path)
    del workbook["ERP Link"]
    workbook.save(path)
    workbook.close()
    before = path.read_bytes()
    component = replace(job, entity_id="component", parent_job_id="assembly", purchase_order_line_item_id="")
    with pytest.raises(RuntimeError, match="unlinked legacy inspection"):
        sync_traveler_inspection(component, traveler)
    assert path.read_bytes() == before
