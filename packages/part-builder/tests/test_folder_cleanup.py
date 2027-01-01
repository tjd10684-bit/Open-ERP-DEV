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
from qms_common import commit_hooks, database, document_store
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


def test_database_deletion_without_provenance_can_be_flagged_but_not_deleted(shop):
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


def test_rebuild_part_reuses_a_tagged_orphans_id_and_restores_its_name(shop):
    root, folder, build, _db = shop
    with database.open_connection() as connection:
        connection.execute("DELETE FROM part_builds WHERE id=?", (build.entity_id,))
    candidate, = cleanup.scan(root)
    cleanup.rename_orphan(root, candidate)
    flagged, = cleanup.scan(root)
    part_id, rebuilt = cleanup.rebuild_part(root, flagged, "TEST", "A")
    assert (part_id, rebuilt) == (build.entity_id, folder)
    saved = PartBuildStore.load(part_id)
    assert (saved.customer, saved.part_number, saved.revision, saved.operation_lines) == ("Example", "TEST", "A", [])
    assert ensure_part_build_folder(root, saved) == folder
    assert (folder / "DRAWINGS" / "drawing.pdf").read_bytes() == b"example drawing"
    assert cleanup.scan(root) == []


def test_rebuild_part_gives_an_untagged_orphan_a_new_id_and_finds_its_customer_by_name(shop):
    root, folder, _build, _db = shop
    customer_folder = folder.parents[2]
    (customer_folder / document_store.FOLDER_TAG_NAME).unlink()
    with database.open_connection() as connection:
        connection.execute("DELETE FROM record_folders WHERE record_type='customer'")
    orphan = folder.parent.with_name("OLD-1") / "NO REV"
    orphan.mkdir(parents=True)
    (orphan / "archive.pdf").write_bytes(b"archive")
    candidate, = cleanup.scan(root)
    part_id, rebuilt = cleanup.rebuild_part(root, candidate, "OLD/1", "")
    assert part_id and rebuilt == orphan
    saved = PartBuildStore.load(part_id)
    assert (saved.customer, saved.part_number, saved.revision) == ("Example", "OLD/1", "")
    assert ensure_part_build_folder(root, saved) == orphan
    assert document_store.read_folder_tag(customer_folder).record_type == "customer"
    assert {path.name for path in orphan.iterdir()} >= {"archive.pdf", "DRAWINGS", "JOBS"}


@pytest.mark.parametrize("problem", ["wrong_part", "wrong_revision", "changed"])
def test_rebuild_part_refuses_other_names_and_changed_folders(shop, problem):
    root, folder, build, _db = shop
    with database.open_connection() as connection:
        connection.execute("DELETE FROM part_builds WHERE id=?", (build.entity_id,))
    candidate, = cleanup.scan(root)
    cleanup.rename_orphan(root, candidate)
    candidate, = cleanup.scan(root)
    part_number, revision = {"wrong_part": ("TEST2", "A"), "wrong_revision": ("TEST", "B")}.get(problem, ("TEST", "A"))
    if problem == "changed":
        (candidate.path / "added.pdf").write_bytes(b"new")
    with pytest.raises(document_store.DocumentStoreError, match="belong in|changed since"):
        cleanup.rebuild_part(root, candidate, part_number, revision)
    assert PartBuildStore.load(build.entity_id) is None and candidate.path.is_dir()


def test_rebuild_refuses_a_file_in_place_of_a_subfolder_before_renaming(shop):
    root, folder, _build, _db = shop
    flagged = folder.parent.with_name("OLD") / "ORPHANED - REV B"
    flagged.mkdir(parents=True)
    (flagged / "DRAWINGS").write_bytes(b"manual archive")
    candidate, = cleanup.scan(root)

    with pytest.raises(document_store.DocumentStoreError, match="DRAWINGS"):
        cleanup.rebuild_part(root, candidate, "OLD", "B")

    assert not flagged.with_name("REV B").exists()
    assert (flagged / "DRAWINGS").read_bytes() == b"manual archive"
    assert not PartBuildStore.find_id("Example", "OLD", "B")
    assert cleanup.scan(root) == [candidate]


def test_rebuild_cannot_reuse_a_recorded_deletions_tag_after_a_move(shop):
    root, folder, build, _db = shop
    deleted(shop)
    moved = folder.with_name("ORPHANED - REV A")
    folder.rename(moved)
    candidate, = cleanup.scan(root)
    with pytest.raises(document_store.DocumentStoreError, match="not a current orphan"):
        cleanup.rebuild_part(root, candidate, "TEST", "A")
    assert moved.is_dir() and PartBuildStore.load(build.entity_id) is None


def test_rebuild_undoes_rename_new_tags_and_only_new_subfolders_on_commit_failure(shop, monkeypatch):
    root, folder, _build, _db = shop
    customer = folder.parents[2]
    (customer / document_store.FOLDER_TAG_NAME).unlink()
    flagged = folder.parent.with_name("OLD") / "ORPHANED - NO REV"
    (flagged / "DRAWINGS").mkdir(parents=True)
    (flagged / "DRAWINGS" / "original.pdf").write_bytes(b"print")
    (flagged / "JOBS").mkdir()
    candidate, = cleanup.scan(root)
    restored = flagged.with_name("NO REV")

    def fail_commit(connection):
        if restored.is_dir():
            assert document_store.read_folder_tag(restored) and document_store.read_folder_tag(customer)
            assert (restored / "PROGRAMS").is_dir()
            raise database.DatabaseError("commit failed")

    with monkeypatch.context() as patch:
        patch.setattr(commit_hooks, "before_commit", fail_commit)
        with pytest.raises(database.DatabaseError, match="commit failed"):
            cleanup.rebuild_part(root, candidate, "OLD", "")

    assert not restored.exists() and not (customer / document_store.FOLDER_TAG_NAME).exists()
    assert not PartBuildStore.find_id("Example", "OLD", "")
    assert cleanup.scan(root) == [candidate]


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
    from erp_api.recovery import restore_database_from_exports

    root, _folder, _build, _db = shop
    candidate = deleted(shop)
    acknowledge_reminder(candidate.root_id)
    snapshot = database.create_recovery_snapshot()
    restored = restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)
    with database.open_connection(restored) as connection:
        row = connection.execute("SELECT * FROM deleted_part_folders").fetchone()
        assert row["part_build_id"] == candidate.part_id and row["root_id"] == candidate.root_id
        assert connection.execute("SELECT * FROM document_cleanup_reminders").fetchone()
