import pytest

from qms_common import database as suite_database
from qms_common.database import DatabaseError, create_database_file
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from job_traveler import persistence as traveler_persistence
from job_traveler.traveler_factory import build_job_and_traveler, build_job_tree
from job_traveler.persistence import (
    JobStore, JobTravelerStore, save_job_and_traveler, save_job_tree,
)
from job_traveler.job_model import Job
from job_traveler.report_generator import _display


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def _sample_part_build() -> PartBuild:
    return PartBuild(
        part_number="SMT520760",
        revision="A",
        customer="Acme Co",
        operation_lines=[
            OperationLine(op_type="Mill", description="Rough mill features", total_minutes=12),
            OperationLine(description="Deburr all edges, break sharp corners"),
            OperationLine(description="Material cert", line_charge=0.5),
            OperationLine(op_type="Finish - Black Ox", description="Black oxide finish"),
        ],
        expense_lines=[ExpenseLine(name="Material", cost=3.0)],
    )


def test_build_job_and_traveler_freezes_header_and_skips_charge_lines(selected_database):
    part_build = _sample_part_build()

    job, traveler = build_job_and_traveler(
        part_build,
        quantity=4,
        due_date="2026-04-01",
        customer="Acme Co",
        po_number="PO-1001",
    )

    assert job.part_number == "SMT520760"
    assert job.part_build_id == part_build.entity_id
    assert job.quantity == 4
    assert job.due_date == "2026-04-01"
    assert job.status == "Open"
    assert traveler.job_id == job.entity_id
    assert traveler.po_number == "PO-1001"
    # Charge-only line (Material cert) is dropped; operation + note lines are kept.
    assert [step.step_kind for step in traveler.operation_steps] == ["operation", "note", "operation"]
    assert traveler.operation_steps[0].op_type == "Mill"
    assert traveler.operation_steps[0].value_add is True
    assert traveler.operation_steps[1].description == "Deburr all edges, break sharp corners"
    assert traveler.operation_steps[2].op_type == "Finish - Black Ox"
    assert traveler.operation_steps[2].value_add is False


def test_report_display_escapes_user_text():
    assert _display("AT&T <Shop>") == "AT&amp;T &lt;Shop&gt;"


def test_job_and_traveler_store_round_trip(selected_database):
    part_build = _sample_part_build()
    PartBuildStore.save(part_build)

    job, traveler = build_job_and_traveler(
        part_build, quantity=4, due_date="2026-04-01", customer="Acme Co", po_number="PO-1001"
    )

    JobStore.save(job)
    JobTravelerStore.save(traveler)

    restored_job = JobStore.load(job.entity_id)
    restored_traveler = JobTravelerStore.load(traveler.entity_id)

    assert restored_job is not None
    assert restored_job.part_number == "SMT520760"
    assert restored_job.quantity == 4
    assert restored_traveler is not None
    assert restored_traveler.job_id == job.entity_id
    assert [step.step_kind for step in restored_traveler.operation_steps] == [
        "operation",
        "note",
        "operation",
    ]
    assert restored_traveler.operation_steps[2].value_add is False


def test_save_job_and_traveler_rolls_back_job_when_traveler_save_fails(
    selected_database, monkeypatch
):
    part_build = _sample_part_build()
    PartBuildStore.save(part_build)
    job, traveler = build_job_and_traveler(
        part_build, quantity=4, due_date="2026-04-01", customer="Acme Co"
    )

    def fail_traveler_save(*_args, **_kwargs):
        raise DatabaseError("forced traveler failure")

    monkeypatch.setattr(
        traveler_persistence, "_save_traveler_with_connection", fail_traveler_save
    )

    with pytest.raises(DatabaseError, match="forced traveler failure"):
        save_job_and_traveler(job, traveler)

    assert JobStore.load(job.entity_id) is None


def test_job_store_rejects_a_missing_part_build_reference(selected_database):
    job = Job(part_number="SMT520760", part_build_id="missing-part")
    with pytest.raises(DatabaseError, match="Could not save job"):
        JobStore.save(job)


def test_job_tree_builds_nested_component_quantities_and_purchased_requirements(selected_database):
    end_cap = PartBuild(part_number="CAP-100", revision="A", operation_lines=[
        OperationLine(op_type="Mill", description="Machine cap"),
    ])
    PartBuildStore.save(end_cap)
    body_step = OperationLine(op_type="Sub Component", description="Install end caps")
    body = PartBuild(
        part_number="BODY-100", revision="A", operation_lines=[body_step],
        expense_lines=[ExpenseLine(
            name="End cap", component_build_id=end_cap.entity_id, component_quantity=2,
            linked_operation_id=body_step.entity_id,
        )],
    )
    PartBuildStore.save(body)
    assembly_step = OperationLine(op_type="Sub Component", description="Install body")
    assembly = PartBuild(
        part_number="UNIT-100", revision="A", operation_lines=[assembly_step],
        expense_lines=[
            ExpenseLine(name="Body", component_build_id=body.entity_id, component_quantity=1,
                        linked_operation_id=assembly_step.entity_id),
            ExpenseLine(name="Fasteners", package_quantity=50, assembly_quantity=4, cost_per_package=20),
        ],
    )
    PartBuildStore.save(assembly)

    tree = build_job_tree(
        assembly, 10, "2026-12-20", "Example Co", "PO-1001", "po-id", "line-id",
    )

    assert tree.job.purchase_order_line_item_id == "line-id"
    assert tree.job.parent_job_id == ""
    assert tree.children[0].job.quantity == 10
    assert tree.children[0].job.quantity_per_parent == 1
    assert tree.children[0].children[0].job.quantity == 20
    assert tree.children[0].children[0].job.quantity_per_parent == 2
    assert tree.children[0].children[0].job.due_date == "2026-12-10"
    assert tree.children[0].job.due_date == "2026-12-15"
    assert tree.purchased_requirements[0].required_quantity == 40
    assert all(
        not any(step.op_type == "Sub Component" for step in node.traveler.operation_steps)
        for node in (tree, *tree.children, *tree.children[0].children)
    )


def test_job_tree_save_round_trip_and_received_state(selected_database):
    component = PartBuild(part_number="CAP-100", revision="A")
    PartBuildStore.save(component)
    assembly_step = OperationLine(op_type="Sub Component", description="Install cap")
    assembly = PartBuild(
        part_number="UNIT-100", revision="A", operation_lines=[assembly_step],
        expense_lines=[
            ExpenseLine(name="Cap", component_build_id=component.entity_id, component_quantity=2,
                        linked_operation_id=assembly_step.entity_id),
            ExpenseLine(name="Fasteners", package_quantity=20, assembly_quantity=4, cost_per_package=5),
        ],
    )
    PartBuildStore.save(assembly)
    order = PurchaseOrder(po_number="PO-1001", customer="Example Co")
    order.add_line_item("UNIT-100", "A", 3, "2026-12-20", part_build_id=assembly.entity_id)
    PurchaseOrderStore.save(order)
    line = order.line_items[0]
    tree = build_job_tree(
        assembly, 3, line.due_date, order.customer, order.po_number,
        order.entity_id, line.entity_id,
    )
    tree.purchased_requirements[0].received = True

    save_job_tree(tree, as_new=True)
    child = tree.children[0].job
    assert JobStore.load(child.entity_id).parent_job_id == tree.job.entity_id
    assert child.purchase_order_line_item_id == ""
    assert child.quantity == 6
    requirements = JobStore.purchased_requirements(tree.job.entity_id)
    assert len(requirements) == 1
    assert requirements[0].required_quantity == 12

    refreshed = build_job_tree(
        assembly, 5, "2026-12-22", "Example Co", "PO-1001",
        order.entity_id, line.entity_id,
    )
    refreshed.job.entity_id = tree.job.entity_id
    refreshed.traveler.entity_id = tree.traveler.entity_id
    refreshed.children[0].job.entity_id = child.entity_id
    refreshed.children[0].traveler.entity_id = tree.children[0].traveler.entity_id
    refreshed.children[0].job.parent_job_id = tree.job.entity_id
    save_job_tree(refreshed)

    assert JobStore.load(child.entity_id).quantity == 10
    assert JobStore.purchased_requirements(tree.job.entity_id)[0].received is True


def test_job_store_list_for_purchase_order_tracks_covered_lines(selected_database):
    part_build = _sample_part_build()
    PartBuildStore.save(part_build)

    purchase_order = PurchaseOrder(po_number="PO-1001", customer="Acme Co")
    purchase_order.add_line_item("SMT520760", "A", 4, "2026-04-01", part_build_id=part_build.entity_id)
    purchase_order.add_line_item("SMT520760", "A", 8, "2026-05-01", part_build_id=part_build.entity_id)
    PurchaseOrderStore.save(purchase_order)

    covered_line = purchase_order.line_items[0]
    job, traveler = build_job_and_traveler(
        part_build,
        quantity=covered_line.quantity,
        due_date=covered_line.due_date,
        customer=purchase_order.customer,
        po_number=purchase_order.po_number,
        purchase_order_id=purchase_order.entity_id,
        purchase_order_line_item_id=covered_line.entity_id,
    )
    JobStore.save(job)
    JobTravelerStore.save(traveler)

    existing = JobStore.list_for_purchase_order(purchase_order.entity_id)
    covered_ids = {row["purchase_order_line_item_id"] for row in existing}

    assert covered_ids == {covered_line.entity_id}
    uncovered_line = purchase_order.line_items[1]
    assert uncovered_line.entity_id not in covered_ids


def test_job_traveler_store_save_as_new_assigns_fresh_entity_ids(selected_database):
    part_build = _sample_part_build()
    PartBuildStore.save(part_build)
    job, traveler = build_job_and_traveler(
        part_build, quantity=4, due_date="2026-04-01", customer="Acme Co"
    )
    JobStore.save(job)
    JobTravelerStore.save(traveler)

    original_traveler_id = traveler.entity_id
    original_step_id = traveler.operation_steps[0].entity_id

    JobTravelerStore.save(traveler, as_new=True)

    assert traveler.entity_id != original_traveler_id
    assert traveler.operation_steps[0].entity_id != original_step_id
    assert JobTravelerStore.load(original_traveler_id) is not None
    assert JobTravelerStore.load(traveler.entity_id) is not None


def test_tree_copy_and_failed_save_preserve_identity_and_allow_retry(selected_database, monkeypatch):
    from copy import deepcopy
    import sqlite3

    component = _sample_part_build()
    PartBuildStore.save(component)
    step = OperationLine(op_type="Sub Component", description="Install component")
    assembly = PartBuild(part_number="ASM-200", operation_lines=[step], expense_lines=[
        ExpenseLine(name="Component", component_build_id=component.entity_id, component_quantity=2,
                    linked_operation_id=step.entity_id),
        ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=3, cost_per_package=1),
    ])
    PartBuildStore.save(assembly)
    tree = build_job_tree(assembly, 4, "2026-12-20", "Example Co")
    save_job_tree(tree)
    original = deepcopy(tree)
    save_traveler = traveler_persistence._save_traveler_with_connection

    def fail_component(connection, traveler, *args):
        if traveler.part_number == component.part_number:
            raise sqlite3.IntegrityError("test rollback")
        return save_traveler(connection, traveler, *args)

    monkeypatch.setattr(traveler_persistence, "_save_traveler_with_connection", fail_component)
    with pytest.raises(DatabaseError, match="test rollback"):
        save_job_tree(tree, as_new=True)
    assert tree == original
    assert len(JobStore.list_summaries()) == 2
    monkeypatch.setattr(traveler_persistence, "_save_traveler_with_connection", save_traveler)
    save_job_tree(tree, as_new=True)
    assert tree.job.entity_id != original.job.entity_id
    assert tree.children[0].job.parent_job_id == tree.job.entity_id
    assert tree.purchased_requirements[0].entity_id != original.purchased_requirements[0].entity_id
    assert tree.children[0].traveler.operation_steps[0].entity_id != original.children[0].traveler.operation_steps[0].entity_id
    assert JobTravelerStore.load(tree.children[0].traveler.entity_id) == tree.children[0].traveler
    save_job_tree(tree)
    assert len(JobStore.list_summaries()) == 4


def test_upgrade_preserves_legacy_component_date_edits(selected_database):
    component = PartBuild(part_number="CAP-300")
    PartBuildStore.save(component)
    step = OperationLine(op_type="Sub Component", description="Fit cap")
    assembly = PartBuild(part_number="UNIT-300", operation_lines=[step], expense_lines=[
        ExpenseLine(name="Cap", component_build_id=component.entity_id, component_quantity=1,
                    linked_operation_id=step.entity_id),
    ])
    PartBuildStore.save(assembly)
    tree = build_job_tree(assembly, 2, "2026-12-20", "Example Co",
                          due_date_overrides={(component.entity_id,): "2026-12-18"})
    save_job_tree(tree)
    with suite_database.open_connection() as connection:
        connection.execute("ALTER TABLE jobs DROP COLUMN due_date_override")
        connection.execute("UPDATE schema_migrations SET version=2 WHERE module='job_traveler'")
    child = JobStore.load(tree.children[0].job.entity_id)
    assert child.due_date == "2026-12-18" and child.due_date_override
    assert not JobStore.load(tree.job.entity_id).due_date_override
