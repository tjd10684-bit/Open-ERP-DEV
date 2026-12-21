from pathlib import Path, PurePosixPath

import pytest

from qms_common import database as suite_database
from qms_common import document_store as ds
from qms_common import record_folders as rf


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    database = suite_database.create_database_file(tmp_path / "suite.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", database)
    return ds.setup_document_root(tmp_path / "G" / "ERP", database_path=database)


def test_folder_is_created_tagged_and_linked_on_first_use(root):
    folder = rf.ensure_record_folder(
        root, rf.CUSTOMER, "c1", "100 CUSTOMERS/SMT - Sampleton", subfolders=("QUOTES",)
    )

    assert folder == root / "100 CUSTOMERS" / "SMT - Sampleton"
    assert (folder / "QUOTES").is_dir()
    assert ds.read_folder_tag(folder) == ds.FolderTag("customer", "c1")
    assert rf.get_record_folder(rf.CUSTOMER, "c1") == "100 CUSTOMERS/SMT - Sampleton"
    assert rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "elsewhere") == folder


def test_record_without_a_folder_is_not_searched_for(root, monkeypatch):
    monkeypatch.setattr(rf, "find_tagged_folder", lambda *_args: pytest.fail("searched"))

    assert rf.locate_record_folder(root, rf.CUSTOMER, "never-created") is None


def test_moved_folder_is_found_by_tag_and_link_repaired(root):
    folder = rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/SMT")
    moved = root / "100 CUSTOMERS" / "SMT - Renamed in Explorer"
    folder.rename(moved)

    assert rf.locate_record_folder(root, rf.CUSTOMER, "c1") == moved
    assert rf.get_record_folder(rf.CUSTOMER, "c1") == "100 CUSTOMERS/SMT - Renamed in Explorer"


def test_deleted_folder_is_recreated(root):
    folder = rf.ensure_record_folder(root, rf.JOB, "j1", "JOBS/PO 1")
    (folder / ds.FOLDER_TAG_NAME).unlink()
    folder.rmdir()

    assert rf.ensure_record_folder(root, rf.JOB, "j1", "JOBS/PO 1") == folder
    assert folder.is_dir()


def test_existing_untagged_folder_is_adopted_and_another_records_folder_is_skipped(root):
    manual = root / "100 CUSTOMERS" / "SMT"
    manual.mkdir(parents=True)
    (manual / "drawing.pdf").write_bytes(b"x")

    assert rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/SMT") == manual
    second = rf.ensure_record_folder(root, rf.CUSTOMER, "c2", "100 CUSTOMERS/SMT")
    assert second == root / "100 CUSTOMERS" / "SMT (2)"
    assert (manual / "drawing.pdf").exists()


def test_move_updates_links_of_folders_inside(root):
    rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/SMT - Old")
    rf.ensure_record_folder(root, rf.PART_BUILD, "p1", "100 CUSTOMERS/SMT - Old/PARTS/A/REV 1")

    assert rf.planned_move(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/SMT - Old") is None
    current, destination = rf.planned_move(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/SMT - New")
    assert (current.name, destination.name) == ("SMT - Old", "SMT - New")

    moved = rf.move_record_folder(root, rf.CUSTOMER, "c1", PurePosixPath("100 CUSTOMERS/SMT - New"))

    assert moved.is_dir() and not current.exists()
    assert rf.get_record_folder(rf.PART_BUILD, "p1") == "100 CUSTOMERS/SMT - New/PARTS/A/REV 1"


def test_move_never_overwrites(root):
    rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/A")
    (root / "100 CUSTOMERS" / "B").mkdir()

    with pytest.raises(ds.DocumentStoreError):
        rf.move_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/B")
    assert (root / "100 CUSTOMERS" / "A").is_dir()


def test_move_waits_out_a_brief_lock_but_reports_a_lasting_one(root, monkeypatch):
    rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/A")
    real_rename = Path.rename
    refusals = []

    def locked(self, target):
        # Windows refuses to rename a folder while a program (antivirus, a sync client) reads a file in it.
        if len(refusals) < locks:
            refusals.append(self)
            raise PermissionError(5, "Access is denied")
        return real_rename(self, target)

    monkeypatch.setattr(rf, "RENAME_RETRY_SECONDS", 0)
    monkeypatch.setattr(Path, "rename", locked)

    locks = rf.RENAME_ATTEMPTS - 1
    assert rf.move_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/B") == root / "100 CUSTOMERS" / "B"

    refusals.clear()
    locks = rf.RENAME_ATTEMPTS
    with pytest.raises(ds.DocumentStoreError, match="Access is denied"):
        rf.move_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/C")
    assert len(refusals) == rf.RENAME_ATTEMPTS and (root / "100 CUSTOMERS" / "B").is_dir()


def test_no_move_is_offered_onto_a_name_another_records_folder_holds(root):
    rf.ensure_record_folder(root, rf.PART_BUILD, "old", "PARTS/A/REV C")
    second = rf.ensure_record_folder(root, rf.PART_BUILD, "new", "PARTS/A/REV C")
    assert second.name == "REV C (2)"

    assert rf.planned_move(root, rf.PART_BUILD, "new", "PARTS/A/REV C") is None
    (root / "PARTS" / "A" / "REV C").rename(root / "PARTS" / "A" / "REV C - retired")
    assert rf.planned_move(root, rf.PART_BUILD, "new", "PARTS/A/REV C") == (
        second, root / "PARTS" / "A" / "REV C"
    )


def test_unsaved_record_cannot_have_a_folder(root):
    with pytest.raises(ds.DocumentStoreError):
        rf.ensure_record_folder(root, rf.CUSTOMER, "", "100 CUSTOMERS/A")


def test_record_folders_are_exported_for_recovery(root, tmp_path):
    rf.ensure_record_folder(root, rf.CUSTOMER, "c1", "100 CUSTOMERS/A")

    snapshot = suite_database.create_recovery_snapshot()

    text = (snapshot / "documents.json").read_text(encoding="utf-8")
    assert '"record_folders"' in text and "100 CUSTOMERS/A" in text
