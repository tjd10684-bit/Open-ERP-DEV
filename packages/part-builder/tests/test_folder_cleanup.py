from dataclasses import replace
from datetime import date
import os
import shutil
import subprocess

import pytest

from customer_registry.customer_model import Customer
from customer_registry.persistence import CustomerStore
from part_builder import folder_cleanup as cleanup, lifecycle
from part_builder.folders import ensure_part_build_folder
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from qms_common import database, document_store
from qms_common.document_cleanup import acknowledge_reminder, reminder_due
from qms_common.record_folders import PART_BUILD, set_record_folder


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    db = database.create_database_file(tmp_path / "shop.sqlite3")
    monkeypatch.setattr(database, "_database_path", db)
    CustomerStore.save(Customer(name="Example", customer_code="EX"))
    root = document_store.setup_document_root(tmp_path / "Documents")
    build = PartBuild(customer="Example", part_number="TEST", revision="A")
    PartBuildStore.save(build)
    folder = ensure_part_build_folder(root, build)
    (folder / "DRAWINGS" / "drawing.pdf").write_bytes(b"example drawing")
    return root, folder, build, db


def deleted(shop):
    root, folder, build, _db = shop
    lifecycle.delete_unused(build.entity_id)
    candidates = cleanup.scan(root)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.eligible
    return candidate


def test_only_recorded_deletions_are_eligible_and_cleanup_keeps_parents(shop):
    root, folder, build, _db = shop
    assert cleanup.scan(root) == []
    candidate = deleted(shop)
    assert folder.is_dir()
    assert candidate.part_id == build.entity_id and candidate.deleted_at
    cleanup.delete_folder(root, candidate)
    assert not folder.exists()
    assert folder.parent.is_dir() and folder.parent.parent.is_dir()
    assert cleanup.scan(root) == []
    with database.open_connection() as connection:
        assert connection.execute("SELECT cleaned_at FROM deleted_part_folders").fetchone()[0]


def test_database_deletion_without_provenance_is_rename_only(shop):
    root, folder, build, _db = shop
    with database.open_connection() as connection:
        connection.execute("DELETE FROM part_builds WHERE id=?", (build.entity_id,))
    candidate, = cleanup.scan(root)
    assert not candidate.eligible
    with pytest.raises(document_store.DocumentStoreError, match="recorded"):
        cleanup.delete_folder(root, candidate)
    new_folder = cleanup.rename_orphan(root, candidate)
    assert new_folder.name == "ORPHANED - REV A"
    assert (new_folder / "DRAWINGS" / "drawing.pdf").exists()
    candidate, = cleanup.scan(root)
    assert not candidate.eligible
    assert cleanup.rename_orphan(root, candidate) == new_folder


def test_untagged_standard_revision_is_review_only_but_live_revision_is_not_orphan(shop):
    root, folder, _build, _db = shop
    (folder / document_store.FOLDER_TAG_NAME).unlink()
    assert cleanup.scan(root) == []
    orphan = folder.parent.with_name("OLD") / "NO REV"
    orphan.mkdir(parents=True)
    (orphan / "archive.pdf").write_bytes(b"archive")
    candidate, = cleanup.scan(root)
    assert candidate.path == orphan and not candidate.eligible
    renamed = cleanup.rename_orphan(root, candidate)
    assert (renamed / "archive.pdf").exists()
    with pytest.raises(document_store.DocumentStoreError):
        cleanup.delete_folder(root, replace(candidate, path=renamed, eligible=True))


def test_arbitrary_manual_folders_are_not_orphans(shop):
    root, _folder, _build, _db = shop
    (root / "manual archive").mkdir()
    assert cleanup.scan(root) == []


@pytest.mark.parametrize("kind", ["restored", "same_identity", "nested_tag", "folder_link", "file_link", "workbook"])
def test_revalidation_blocks_new_work_or_references_after_scan(shop, kind):
    root, folder, build, _db = shop
    candidate = deleted(shop)
    if kind == "restored":
        PartBuildStore.save(build)
    elif kind == "same_identity":
        PartBuildStore.save(PartBuild(customer=build.customer, part_number=build.part_number, revision=build.revision))
    elif kind == "nested_tag":
        child = folder / "JOB"
        child.mkdir()
        document_store.write_folder_tag(child, "job", "another-record")
    elif kind == "folder_link":
        set_record_folder("job", "job-id", document_store.to_relative(root, folder / "DRAWINGS"))
    elif kind == "file_link":
        with database.open_connection() as connection:
            connection.execute("CREATE TABLE attachments (id TEXT, file_path TEXT)")
            connection.execute("INSERT INTO attachments VALUES (?, ?)", ("doc", str(folder / "DRAWINGS" / "drawing.pdf")))
    elif kind == "workbook":
        (folder / "inspection.xlsx").write_bytes(b"history")
    with pytest.raises(document_store.DocumentStoreError):
        cleanup.delete_folder(root, candidate)
    assert folder.exists()
    assert not any(row.eligible for row in cleanup.scan(root))


def test_restored_history_in_relocated_folder_blocks_cleanup(shop):
    from quote_builder.persistence import QuoteStore
    from quote_builder.quote_model import Quote

    root, folder, build, _db = shop
    relocated = folder.with_name("CUSTOM NAME")
    folder.rename(relocated)
    set_record_folder(PART_BUILD, build.entity_id, document_store.to_relative(root, relocated))
    candidate = deleted((root, relocated, build, shop[3]))
    QuoteStore.save(Quote(customer=build.customer, part_number=build.part_number, revision=build.revision))
    with pytest.raises(document_store.DocumentStoreError, match="history"):
        cleanup.delete_folder(root, candidate)
    assert relocated.is_dir()


def test_missing_tag_blocks_cleanup(shop):
    root, folder, _build, _db = shop
    candidate = deleted(shop)
    (folder / document_store.FOLDER_TAG_NAME).unlink()
    with pytest.raises(document_store.DocumentStoreError, match="tag"):
        cleanup.delete_folder(root, candidate)
    assert not cleanup.scan(root)[0].eligible


@pytest.mark.parametrize("which", ["root", "customer", "parts", "part", "outside"])
def test_root_parent_and_external_targets_are_never_deleted(shop, tmp_path, which):
    root, folder, _build, _db = shop
    candidate = deleted(shop)
    outside = tmp_path / "external"
    outside.mkdir()
    targets = {"root": root, "customer": folder.parents[2], "parts": folder.parents[1],
               "part": folder.parent, "outside": outside}
    target = targets[which]
    with pytest.raises(document_store.DocumentStoreError):
        cleanup.delete_folder(root, replace(candidate, path=target))
    assert target.exists()


def test_nested_reparse_points_block_cleanup(shop, monkeypatch):
    root, folder, _build, _db = shop
    candidate = deleted(shop)
    original = cleanup._check_node

    def reject(path):
        if path.name == "drawing.pdf":
            raise document_store.DocumentStoreError("junction")
        original(path)

    monkeypatch.setattr(cleanup, "_check_node", reject)
    with pytest.raises(document_store.DocumentStoreError, match="junction"):
        cleanup.delete_folder(root, candidate)
    assert folder.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows junction safety")
def test_real_windows_junction_never_deletes_external_files(shop, tmp_path):
    root, folder, _build, _db = shop
    candidate = deleted(shop)
    outside = tmp_path / "external"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("must remain", encoding="utf-8")
    junction = folder / "external shortcut"
    quoted_link = str(junction).replace("'", "''")
    quoted_target = str(outside).replace("'", "''")
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         f"New-Item -ItemType Junction -Path '{quoted_link}' -Target '{quoted_target}'"],
        check=True, capture_output=True,
    )
    try:
        with pytest.raises(document_store.DocumentStoreError, match="junction"):
            cleanup.delete_folder(root, candidate)
        assert sentinel.read_text(encoding="utf-8") == "must remain"
        assert not cleanup.scan(root)[0].eligible
    finally:
        junction.rmdir()


def test_mismatched_root_and_invalid_tags_are_reported(shop):
    root, folder, _build, _db = shop
    candidate = deleted(shop)
    with pytest.raises(document_store.DocumentStoreError, match="another document root"):
        cleanup.delete_folder(root, replace(candidate, root_id="another-root"))
    (folder / document_store.FOLDER_TAG_NAME).unlink()
    (folder / document_store.FOLDER_TAG_NAME).write_text("{invalid", encoding="utf-8")
    with pytest.raises(document_store.DocumentStoreError, match="invalid"):
        cleanup.delete_folder(root, candidate)


def test_wrong_root_and_changed_configuration_block_cleanup(shop, tmp_path, monkeypatch):
    root, folder, _build, _db = shop
    candidate = deleted(shop)
    other = tmp_path / "Other Documents"
    other.mkdir()
    monkeypatch.setattr(cleanup, "current_document_root", lambda: other)
    with pytest.raises(document_store.DocumentStoreError, match="changed"):
        cleanup.delete_folder(root, candidate)
    assert folder.exists()


def test_part_restored_and_deleted_again_refreshes_provenance(shop):
    root, _folder, build, _db = shop
    first = deleted(shop)
    PartBuildStore.save(build)
    assert not cleanup.scan(root)[0].eligible
    lifecycle.delete_unused(build.entity_id)
    second, = cleanup.scan(root)
    assert second.eligible and second.deleted_at != first.deleted_at


def test_failed_backup_creates_no_deletion_provenance(shop, monkeypatch):
    _root, folder, build, _db = shop

    def fail(_target=None):
        raise OSError("backup unavailable")

    monkeypatch.setattr("part_builder.deletion.create_recovery_snapshot", fail)
    with pytest.raises(OSError):
        lifecycle.delete_unused(build.entity_id)
    with database.open_connection() as connection:
        assert not connection.execute("SELECT * FROM deleted_part_folders").fetchall()
    assert folder.is_dir() and PartBuildStore.load(build.entity_id) is not None


def test_partial_filesystem_failure_is_reported_and_provenance_retained(shop, monkeypatch):
    root, folder, _build, _db = shop
    candidate = deleted(shop)

    def fail(path):
        (path / "DRAWINGS" / "drawing.pdf").unlink()
        raise PermissionError("file in use")

    monkeypatch.setattr(shutil, "rmtree", fail)
    with pytest.raises(PermissionError):
        cleanup.delete_folder(root, candidate)
    with database.open_connection() as connection:
        assert not connection.execute("SELECT cleaned_at FROM deleted_part_folders").fetchone()[0]
    assert folder.exists() and cleanup.scan(root)[0].eligible


def test_rename_does_not_overwrite_existing_destination(shop):
    root, folder, build, _db = shop
    with database.open_connection() as connection:
        connection.execute("DELETE FROM part_builds WHERE id=?", (build.entity_id,))
    candidate, = cleanup.scan(root)
    folder.with_name("ORPHANED - REV A").mkdir()
    with pytest.raises(document_store.DocumentStoreError, match="destination"):
        cleanup.rename_orphan(root, candidate)
    assert folder.is_dir()


def test_monthly_reminder_is_shared_persistent_and_root_specific(shop):
    root, _folder, _build, _db = shop
    root_id = cleanup.root_identity(root)
    assert reminder_due(root_id, date(2026, 10, 14))
    acknowledge_reminder(root_id, date(2026, 10, 14))
    assert not reminder_due(root_id, date(2026, 10, 31))
    assert reminder_due(root_id, date(2026, 11, 1))
    assert reminder_due(root_id, date(2027, 1, 1))
    assert reminder_due("other-root", date(2026, 10, 14))


def test_recovery_roundtrip_preserves_cleanup_provenance(shop, tmp_path):
    from master_front_end.recovery import restore_database_from_exports

    root, _folder, _build, _db = shop
    candidate = deleted(shop)
    acknowledge_reminder(candidate.root_id)
    snapshot = database.create_recovery_snapshot()
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with database.open_connection(restored) as connection:
        row = connection.execute("SELECT * FROM deleted_part_folders").fetchone()
        assert row["part_build_id"] == candidate.part_id and row["root_id"] == candidate.root_id
        assert connection.execute("SELECT * FROM document_cleanup_reminders").fetchone()
