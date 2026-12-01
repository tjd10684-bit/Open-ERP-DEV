import pytest

from customer_registry.customer_model import Customer
from customer_registry.folders import ensure_customer_folder
from customer_registry.persistence import CustomerStore
from job_traveler.folders import ensure_job_folder, job_target
from job_traveler.job_model import Job
from part_builder.folders import ensure_part_build_folder, part_build_target
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from po_builder.folders import ensure_purchase_order_folder, purchase_order_target
from po_builder.persistence import PurchaseOrderStore
from po_builder.po_model import PurchaseOrder
from qms_common import database as suite_database
from qms_common import document_store as ds
from qms_common import record_folders as rf


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    database = suite_database.create_database_file(tmp_path / "suite.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", database)
    return ds.setup_document_root(tmp_path / "ERP", database_path=database)


@pytest.fixture
def customer():
    record = Customer(name="Sampleton Materials", customer_code="SMT")
    CustomerStore.save(record, as_new=True)
    return record


def _relative(root, folder):
    return folder.relative_to(root).as_posix()


def test_records_get_folders_in_the_standard_layout(root, customer):
    part = PartBuild(part_number="ABC-1", revision="B", customer="sampleton materials")
    PartBuildStore.save(part)
    standard = PurchaseOrder(po_number="4500", customer=customer.name, date_received="2025-03-04")
    standard.add_line_item("ABC-1", "B", 5, "2025-04-01", part.entity_id)
    PurchaseOrderStore.save(standard)
    blanket = PurchaseOrder(po_number="9000", customer=customer.name, date_received="2024-12-30",
                            order_type="Blanket")
    blanket.add_line_item("ABC-1", "B", 100, "2025-12-31", part.entity_id)
    PurchaseOrderStore.save(blanket)
    release = PurchaseOrder(po_number="9000", customer=customer.name, date_received="2025-02-01",
                            order_type="Release", blanket_order_id=blanket.entity_id)
    release.add_line_item("ABC-1", "B", 10, "2025-05-09", part.entity_id)
    release.add_line_item("ABC-1", "B", 10, "2025-05-02", part.entity_id)
    PurchaseOrderStore.save(release)
    job = Job(purchase_order_id=release.entity_id, part_build_id=part.entity_id, part_number="ABC-1",
              revision="B", quantity=10, due_date="2025-05-02", customer=customer.name, po_number="9000")

    assert _relative(root, ensure_customer_folder(root, customer)) == "100 CUSTOMERS/SMT - Sampleton Materials"
    revision = ensure_part_build_folder(root, part)
    assert _relative(root, revision) == "100 CUSTOMERS/SMT - Sampleton Materials/PARTS/ABC-1/REV B"
    assert sorted(child.name for child in revision.iterdir() if child.is_dir()) == [
        "DRAWINGS", "INSPECTION PLAN", "JOBS", "PROGRAMS"
    ]
    assert _relative(root, ensure_purchase_order_folder(root, standard)) == (
        "100 CUSTOMERS/SMT - Sampleton Materials/ORDERS/2025/PO 4500"
    )
    assert _relative(root, ensure_purchase_order_folder(root, release)) == (
        "100 CUSTOMERS/SMT - Sampleton Materials/ORDERS/2024/PO 9000/RELEASE R01 - 2025-05-02"
    )
    assert rf.get_record_folder(rf.PURCHASE_ORDER, blanket.entity_id) == (
        "100 CUSTOMERS/SMT - Sampleton Materials/ORDERS/2024/PO 9000"
    )
    assert _relative(root, ensure_job_folder(root, job)) == (
        "100 CUSTOMERS/SMT - Sampleton Materials/PARTS/ABC-1/REV B/JOBS/ABC-1 PO 9000-R01"
    )
    assert str(job_target(root, job)) == _relative(root, ensure_job_folder(root, job))
    assert str(part_build_target(root, part)) == _relative(root, revision)
    assert str(purchase_order_target(root, release)).endswith("PO 9000/RELEASE R01 - 2025-05-02")


def test_children_follow_a_renamed_customer_folder(root, customer):
    ensure_customer_folder(root, customer)
    rf.move_record_folder(root, rf.CUSTOMER, customer.entity_id, "100 CUSTOMERS/SMT - Sampleton")
    part = PartBuild(part_number="X", customer=customer.name)
    PartBuildStore.save(part)

    assert str(part_build_target(root, part)) == "100 CUSTOMERS/SMT - Sampleton/PARTS/X/NO REV"
    assert _relative(root, ensure_part_build_folder(root, part)) == "100 CUSTOMERS/SMT - Sampleton/PARTS/X/NO REV"


def test_quantity_and_due_date_changes_keep_folder_and_duplicate_jobs_separate(root, customer):
    first = Job(part_number="P-7", revision="1", quantity=3, due_date="2025-06-01",
                customer=customer.name, po_number="77")
    second = Job(part_number="P-7", revision="1", quantity=9, due_date="2025-07-01",
                 customer=customer.name, po_number="77")
    folder = ensure_job_folder(root, first)
    other = ensure_job_folder(root, second)
    assert folder != other
    first.quantity, first.due_date = 12, "2025-09-01"
    assert ensure_job_folder(root, first) == folder
    assert str(job_target(root, first)) == _relative(root, folder)
    assert str(job_target(root, second)) == _relative(root, other)


def test_numbered_release_reuses_existing_tagged_folder_without_renaming_files(root, customer):
    from pathlib import PurePosixPath

    parent = PurchaseOrder(customer=customer.name, po_number="78051", order_type="Blanket")
    parent.add_line_item("PART", "A", 100, "2027-01-01")
    PurchaseOrderStore.save(parent)
    release = PurchaseOrder(customer=customer.name, po_number="78051",
                            order_type="Release", blanket_order_id=parent.entity_id)
    release.add_line_item("PART", "A", 10, "2026-11-01")
    PurchaseOrderStore.save(release)
    parent_folder = ensure_purchase_order_folder(root, parent)
    legacy = rf.ensure_record_folder(
        root, rf.PURCHASE_ORDER, release.entity_id,
        PurePosixPath(parent_folder.relative_to(root).as_posix()) / "RELEASE 2026-11-01",
    )
    original = legacy / "Customer PO.pdf"
    original.write_bytes(b"original")
    assert release.display_number == "78051-R01"
    assert ensure_purchase_order_folder(root, release) == legacy
    assert original.read_bytes() == b"original"
    assert not (parent_folder / "RELEASE R01 - 2026-11-01").exists()


def test_job_without_part_build_uses_its_part_details(root, customer):
    job = Job(part_number="P-7", revision="1", quantity=3, due_date="2025-06-01",
              customer=customer.name, po_number="")

    assert _relative(root, ensure_job_folder(root, job)) == (
        "100 CUSTOMERS/SMT - Sampleton Materials/PARTS/P-7/REV 1/JOBS/P-7 PO NONE"
    )


def test_clear_errors_for_missing_customer_details(root):
    nameless = PartBuild(part_number="A")
    with pytest.raises(ds.DocumentStoreError, match="Choose a customer"):
        ensure_part_build_folder(root, nameless)
    unknown = PartBuild(part_number="A", customer="Nobody Inc")
    with pytest.raises(ds.DocumentStoreError, match="not in Contact Registry"):
        ensure_part_build_folder(root, unknown)
    no_code = Customer(name="No Code Co")
    CustomerStore.save(no_code, as_new=True)
    with pytest.raises(ds.DocumentStoreError, match="Contact Code"):
        ensure_customer_folder(root, no_code)
