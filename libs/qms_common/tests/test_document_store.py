import json
import os
from datetime import date
from pathlib import Path, PurePosixPath

import pytest

from qms_common import document_store as ds


ROOT_ID = "db-1234"


def _registry(tmp_path):
    return ds.DocumentRootRegistry(tmp_path / "config" / "document_roots.json")


def _make_root(tmp_path, *parts):
    return ds.create_document_root(tmp_path.joinpath(*parts), ROOT_ID)


def test_create_root_writes_marker_and_standard_folders_without_touching_contents(tmp_path):
    existing = tmp_path / "Example Shop ERP"
    existing.mkdir()
    (existing / "keep.txt").write_text("user file", encoding="utf-8")

    root = ds.create_document_root(existing, ROOT_ID)

    assert ds.read_root_marker(root).root_id == ROOT_ID
    assert ds.read_root_marker(root).name == "Example Shop ERP"
    for name in ds.STANDARD_ROOT_FOLDERS:
        assert (root / name).is_dir()
    assert (root / "keep.txt").read_text(encoding="utf-8") == "user file"
    assert ds.create_document_root(root, ROOT_ID) == root


def test_create_root_rejects_folder_belonging_to_another_database(tmp_path):
    root = _make_root(tmp_path, "ERP")
    with pytest.raises(ds.DocumentStoreError, match="different database"):
        ds.create_document_root(root, "other-db")
    assert ds.read_root_marker(root).root_id == ROOT_ID


def test_root_is_found_on_a_different_drive_letter_and_remembered(tmp_path):
    original_drive = tmp_path / "G"
    other_drive = tmp_path / "H"
    _make_root(tmp_path, "G", "Example Shop ERP")
    moved = _make_root(tmp_path, "H", "Example Shop ERP")
    registry = _registry(tmp_path)
    registry.remember(ROOT_ID, original_drive / "missing")

    found = ds.locate_document_root(
        ROOT_ID, "Example Shop ERP", registry=registry, drives=[other_drive]
    )

    assert found == moved.resolve()
    assert registry.get(ROOT_ID) == moved.resolve()


def test_root_is_found_beside_the_database(tmp_path):
    root = _make_root(tmp_path, "H", "Example Shop ERP")
    database = tmp_path / "H" / "Example Shop" / "DATABASE TESTING" / "erp.sqlite3"

    found = ds.locate_document_root(
        ROOT_ID, "Example Shop ERP", database_path=database, registry=_registry(tmp_path), drives=[]
    )

    assert found == root.resolve()


def test_root_is_found_one_level_below_a_drive(tmp_path):
    root = _make_root(tmp_path, "G", "My Drive", "Example Shop ERP")

    found = ds.locate_document_root(
        ROOT_ID, "Example Shop ERP", registry=_registry(tmp_path), drives=[tmp_path / "G"]
    )

    assert found == root.resolve()


def test_root_with_wrong_id_is_ignored_and_missing_root_is_reported(tmp_path):
    ds.create_document_root(tmp_path / "G" / "Example Shop ERP", "another-db")

    with pytest.raises(ds.DocumentRootUnavailable, match="not found"):
        ds.locate_document_root(
            ROOT_ID, "Example Shop ERP", registry=_registry(tmp_path), drives=[tmp_path / "G"]
        )


def test_registry_tolerates_corrupt_settings(tmp_path):
    registry = _registry(tmp_path)
    registry.settings_path.parent.mkdir(parents=True)
    registry.settings_path.write_text("{not json", encoding="utf-8")
    assert registry.load() == {}
    registry.remember(ROOT_ID, tmp_path)
    assert registry.get(ROOT_ID) == tmp_path.resolve()
    registry.forget(ROOT_ID)
    assert registry.get(ROOT_ID) is None


def test_links_are_relative_inside_root_and_absolute_outside(tmp_path):
    root = _make_root(tmp_path, "G", "ERP")
    inside = root / "100 CUSTOMERS" / "drawing.pdf"
    outside = tmp_path / "Desktop" / "drawing.pdf"

    link = ds.make_link(inside, root)
    assert link == "100 CUSTOMERS/drawing.pdf"
    assert ds.is_root_relative(link)
    assert ds.make_link(outside, root) == str(outside.resolve())
    assert not ds.is_root_relative(ds.make_link(outside, root))
    assert ds.make_link(inside, None) == str(inside.resolve())

    moved_root = _make_root(tmp_path, "H", "ERP")
    assert ds.resolve_link(link, moved_root) == moved_root / "100 CUSTOMERS" / "drawing.pdf"
    assert ds.resolve_link(str(outside), moved_root) == outside


def test_relative_links_cannot_escape_the_root_and_need_an_available_root(tmp_path):
    root = _make_root(tmp_path, "ERP")
    for bad in ("../secret.pdf", "a/../../secret.pdf", ""):
        with pytest.raises(ds.DocumentStoreError):
            ds.resolve_link(bad, root)
    with pytest.raises(ds.DocumentRootUnavailable):
        ds.resolve_link("100 CUSTOMERS/a.pdf", None)


def test_windows_style_relative_links_are_accepted(tmp_path):
    root = _make_root(tmp_path, "ERP")
    assert ds.to_absolute(root, "100 CUSTOMERS\\SMT\\a.pdf") == root / "100 CUSTOMERS" / "SMT" / "a.pdf"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("SMT520310", "SMT520310"),
        ('A/B:C*D?"E<F>G|H', "A-B-C-D--E-F-G-H"),
        ("  spaced   out  ", "spaced out"),
        ("trailing dots...", "trailing dots"),
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        ("Müller Ölwerk", "Müller Ölwerk"),
    ],
)
def test_sanitize_component(raw, expected):
    assert ds.sanitize_component(raw) == expected


def test_sanitize_component_rejects_empty_and_caps_length():
    with pytest.raises(ds.DocumentStoreError):
        ds.sanitize_component(" ... ")
    assert len(ds.sanitize_component("X" * 200)) == ds.COMPONENT_LIMIT


def test_folder_rules_build_the_agreed_layout():
    customer = ds.customer_folder("SMT", "Sampleton Materials")
    part = ds.part_folder(customer, "SMT520310")
    revision = ds.revision_folder(part, "C")
    blanket = ds.order_folder(customer, "2026-08-14", "78051")

    assert customer == PurePosixPath("100 CUSTOMERS/SMT - Sampleton Materials")
    assert revision == PurePosixPath("100 CUSTOMERS/SMT - Sampleton Materials/PARTS/SMT520310/REV C")
    assert [path.name for path in ds.revision_subfolders(revision)] == [
        "DRAWINGS", "PROGRAMS", "INSPECTION PLAN", "JOBS",
    ]
    assert ds.revision_folder(part, "") == part / "NO REV"
    assert blanket == customer / "ORDERS" / "2026" / "PO 78051"
    assert ds.release_folder(blanket, date(2026, 10, 2)) == blanket / "RELEASE 2026-10-02"
    assert ds.job_folder(revision, "78051", "2026-09-18", 24) == (
        revision / "JOBS" / "PO 78051 - 2026-09-18 - QTY 24"
    )
    assert ds.quotes_folder(customer, 2026) == customer / "QUOTES" / "2026"
    assert ds.invoices_folder(customer, date(2026, 1, 5)) == customer / "INVOICES" / "2026"
    assert ds.material_certs_folder(2026) == PurePosixPath("200 MATERIAL CERTS/2026")
    assert ds.receipts_folder("2026") == PurePosixPath("300 FINANCE/RECEIPTS/2026")
    assert ds.payments_folder("2026") == PurePosixPath("300 FINANCE/PAYMENTS/2026")
    assert ds.finance_reports_folder(2026) == PurePosixPath("300 FINANCE/REPORTS/2026")
    assert ds.inbox_folder() == PurePosixPath("900 INBOX")
    assert ds.templates_folder() == PurePosixPath("800 TEMPLATES")


def test_folder_rules_validate_inputs():
    with pytest.raises(ds.DocumentStoreError, match="customer code"):
        ds.customer_folder("", "Sampleton")
    assert ds.customer_folder("SMT") == PurePosixPath("100 CUSTOMERS/SMT")
    customer = ds.customer_folder("BWT", "Brightwater Tool")
    with pytest.raises(ds.DocumentStoreError, match="date"):
        ds.release_folder(customer, "next week")
    with pytest.raises(ds.DocumentStoreError, match="year"):
        ds.quotes_folder(customer, "soon")


def test_path_length_warning():
    assert ds.path_length_warning("C:\\short") is None
    assert "close to" in ds.path_length_warning("C:\\" + "a" * 240)
    assert "may not open" in ds.path_length_warning("C:\\" + "a" * 260)


def test_ensure_folder_creates_inside_root_and_rejects_long_paths(tmp_path):
    root = _make_root(tmp_path, "ERP")
    folder = ds.ensure_folder(root, ds.revision_folder(ds.part_folder(ds.customer_folder("SMT"), "P1"), "A"))
    assert folder.is_dir()
    assert ds.ensure_folder(root, "100 CUSTOMERS/SMT/PARTS/P1/REV A") == folder
    with pytest.raises(ds.DocumentStoreError, match="limit"):
        ds.ensure_folder(root, "/".join(["x" * 60] * 5))


def test_copy_verifies_keeps_source_and_never_overwrites(tmp_path):
    source = tmp_path / "Desktop" / "drawing.pdf"
    source.parent.mkdir()
    source.write_bytes(b"revision C")
    destination = tmp_path / "DRAWINGS"
    destination.mkdir()
    (destination / "drawing.pdf").write_bytes(b"older drawing")

    result = ds.copy_into_folder(source, destination)

    assert result.path == destination / "drawing-02.pdf"
    assert not result.reused
    assert result.path.read_bytes() == b"revision C"
    assert (destination / "drawing.pdf").read_bytes() == b"older drawing"
    assert source.read_bytes() == b"revision C"
    assert result.sha256 == ds.file_sha256(source)
    assert not [path for path in destination.iterdir() if path.name.endswith(".tmp")]


def test_copy_reuses_identical_file_and_renames_on_request(tmp_path):
    source = tmp_path / "cert.pdf"
    source.write_bytes(b"cert")
    destination = tmp_path / "CERTS"
    destination.mkdir()

    first = ds.copy_into_folder(source, destination)
    again = ds.copy_into_folder(source, destination)
    renamed = ds.copy_into_folder(source, destination, "PO 78051 cert.pdf")
    in_place = ds.copy_into_folder(first.path, destination)

    assert again.path == first.path and again.reused
    assert renamed.path == destination / "PO 78051 cert.pdf"
    assert in_place.path == first.path and in_place.reused
    assert sorted(path.name for path in destination.iterdir()) == ["PO 78051 cert.pdf", "cert.pdf"]


def test_copy_rejects_missing_source_destination_and_system_names(tmp_path):
    source = tmp_path / "a.pdf"
    source.write_bytes(b"a")
    with pytest.raises(ds.DocumentStoreError, match="does not exist"):
        ds.copy_into_folder(tmp_path / "missing.pdf", tmp_path)
    with pytest.raises(ds.DocumentStoreError, match="does not exist"):
        ds.copy_into_folder(source, tmp_path / "missing")
    with pytest.raises(ds.DocumentStoreError, match="reserved"):
        ds.copy_into_folder(source, tmp_path, "desktop.ini")


def test_copy_detects_corrupted_copy(tmp_path, monkeypatch):
    source = tmp_path / "a.pdf"
    source.write_bytes(b"original")
    destination = tmp_path / "out"
    destination.mkdir()

    def corrupt_copy(src, dst):
        Path(dst).write_bytes(b"damaged")

    monkeypatch.setattr(ds.shutil, "copy2", corrupt_copy)
    with pytest.raises(ds.DocumentStoreError, match="did not match"):
        ds.copy_into_folder(source, destination)
    assert list(destination.iterdir()) == []


def test_folder_tags_identify_moved_folders(tmp_path):
    root = _make_root(tmp_path, "ERP")
    folder = ds.ensure_folder(root, "100 CUSTOMERS/SMT/PARTS/P1/REV A")
    tag = ds.write_folder_tag(folder, "part_revision", "uuid-1")
    assert ds.read_folder_tag(folder) == tag
    assert ds.write_folder_tag(folder, "part_revision", "uuid-1") == tag

    moved = root / "100 CUSTOMERS" / "SMT" / "PARTS" / "Renamed by user"
    os.rename(folder.parent, moved)

    assert ds.find_tagged_folder(root, "part_revision", "uuid-1") == moved / "REV A"
    assert ds.find_tagged_folder(root, "part_revision", "uuid-2") is None
    assert ds.find_tagged_folder(root, "part_revision", "uuid-1", max_depth=2) is None


def test_folder_tag_is_never_replaced(tmp_path):
    folder = tmp_path / "job"
    folder.mkdir()
    ds.write_folder_tag(folder, "job", "a")
    with pytest.raises(ds.DocumentStoreError, match="another record"):
        ds.write_folder_tag(folder, "job", "b")
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / ds.FOLDER_TAG_NAME).write_text("garbage", encoding="utf-8")
    with pytest.raises(ds.DocumentStoreError, match="unreadable"):
        ds.write_folder_tag(tmp_path / "broken", "job", "a")
    with pytest.raises(ds.DocumentStoreError, match="does not exist"):
        ds.write_folder_tag(tmp_path / "missing", "job", "a")
    assert json.loads((folder / ds.FOLDER_TAG_NAME).read_text(encoding="utf-8"))["id"] == "a"


@pytest.mark.skipif(os.name != "nt", reason="Hidden attribute is Windows-specific")
def test_marker_and_tags_are_hidden_on_windows(tmp_path):
    import ctypes

    root = _make_root(tmp_path, "ERP")
    ds.write_folder_tag(root / "900 INBOX", "inbox", "1")
    for path in (root / ds.ROOT_MARKER_NAME, root / "900 INBOX" / ds.FOLDER_TAG_NAME):
        attributes = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        assert attributes & 0x2


def test_list_documents_skips_system_and_housekeeping_files(tmp_path):
    root = _make_root(tmp_path, "ERP")
    folder = ds.ensure_folder(root, "100 CUSTOMERS/SMT")
    ds.write_folder_tag(folder, "customer", "c1")
    for name in ("a.pdf", "desktop.ini", "~$book.xlsx", ".open-erp-copy-x.tmp"):
        (folder / name).write_bytes(b"x")
    (folder / "sub").mkdir()
    (folder / "sub" / "b.xlsx").write_bytes(b"x")
    (folder / ".tmp.driveupload").mkdir()
    (folder / ".tmp.driveupload" / "c.pdf").write_bytes(b"x")

    assert [path.relative_to(folder).as_posix() for path in ds.list_documents(folder)] == [
        "a.pdf", "sub/b.xlsx",
    ]
    assert [path.name for path in ds.list_documents(folder, recursive=False)] == ["a.pdf"]
    assert ds.list_documents(tmp_path / "missing") == []


def test_recycle_keeps_deleted_items_with_a_record_and_purges_after_the_keep_period(tmp_path):
    from datetime import datetime, timezone

    root = _make_root(tmp_path, "ERP")
    drawings = ds.ensure_folder(root, "100 CUSTOMERS/SMT/PARTS/P1/REV A/DRAWINGS")
    (drawings / "P1.pdf").write_bytes(b"drawing")
    old = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    file_entry = ds.move_to_recycle(root, "100 CUSTOMERS/SMT/PARTS/P1/REV A/DRAWINGS/P1.pdf", reason="deleted",
                                    by="Pat", now=old)
    folder_entry = ds.move_to_recycle(root, "100 CUSTOMERS/SMT/PARTS/P1", reason="deleted")

    recycle = root / ds.RECYCLE_FOLDER_NAME
    assert file_entry.startswith("2026-01-02/030405-")
    assert (recycle / file_entry / "P1.pdf").read_bytes() == b"drawing"
    record = json.loads((recycle / file_entry / ds.RECYCLE_RECORD_NAME).read_text(encoding="utf-8"))
    assert record == {"path": "100 CUSTOMERS/SMT/PARTS/P1/REV A/DRAWINGS/P1.pdf", "kind": "file",
                      "reason": "deleted", "by": "Pat", "at": "2026-01-02T03:04:05+00:00"}
    assert (recycle / folder_entry / "P1" / "REV A" / "DRAWINGS").is_dir()
    assert not (root / "100 CUSTOMERS" / "SMT" / "PARTS" / "P1").exists()
    assert ds.is_system_file(ds.RECYCLE_FOLDER_NAME) and ds.is_system_file(ds.RECYCLE_RECORD_NAME)
    assert ds.list_documents(root) == []
    with pytest.raises(ds.DocumentStoreError, match="does not exist"):
        ds.move_to_recycle(root, "100 CUSTOMERS/SMT/missing.pdf", reason="deleted")

    assert ds.purge_recycle(root, today=date(2026, 4, 2)) == 0
    assert ds.purge_recycle(root, today=date(2026, 4, 3)) == 1
    assert not (recycle / "2026-01-02").exists()
    assert (recycle / folder_entry).is_dir()

# ---------------------------------------------------------------------------
# Database setting, setup and locating
# ---------------------------------------------------------------------------


def _database(tmp_path):
    from qms_common.database import create_database_file

    return create_database_file(tmp_path / "db" / "erp.sqlite3")


def test_root_setting_is_absent_until_set_up(tmp_path):
    database = _database(tmp_path)
    assert ds.load_root_setting(database) is None
    with pytest.raises(ds.DocumentRootNotConfigured, match="Document Folder"):
        ds.current_document_root(database_path=database, registry=_registry(tmp_path), drives=[])


def test_setup_creates_marked_root_and_stores_setting(tmp_path):
    database = _database(tmp_path)
    registry = _registry(tmp_path)

    root = ds.setup_document_root(tmp_path / "G" / "Example Shop ERP", database_path=database, registry=registry)

    setting = ds.load_root_setting(database)
    assert setting.name == "Example Shop ERP"
    assert ds.read_root_marker(root).root_id == setting.root_id
    assert registry.get(setting.root_id) == root
    assert ds.current_document_root(database_path=database, registry=registry, drives=[]) == root
    with pytest.raises(ds.DocumentStoreError, match="already has a document folder"):
        ds.setup_document_root(tmp_path / "other", database_path=database, registry=registry)


def test_setup_refuses_marked_folder_unless_adopted(tmp_path):
    first = _database(tmp_path)
    root = ds.setup_document_root(tmp_path / "ERP", database_path=first, registry=_registry(tmp_path))
    from qms_common.database import create_database_file

    restored = create_database_file(tmp_path / "restored.sqlite3")
    with pytest.raises(ds.DocumentRootAlreadyMarked) as raised:
        ds.setup_document_root(root, database_path=restored, registry=_registry(tmp_path))
    assert raised.value.marker.root_id == ds.load_root_setting(first).root_id
    assert ds.load_root_setting(restored) is None

    ds.setup_document_root(root, database_path=restored, registry=_registry(tmp_path), adopt_existing=True)
    assert ds.load_root_setting(restored) == ds.load_root_setting(first)


def test_current_root_is_found_on_another_computer_by_drive_scan(tmp_path):
    database = _database(tmp_path)
    root = ds.setup_document_root(
        tmp_path / "G" / "Example Shop ERP", database_path=database, registry=_registry(tmp_path)
    )
    other_computer = ds.DocumentRootRegistry(tmp_path / "pc2" / "document_roots.json")
    os.rename(tmp_path / "G", tmp_path / "H")

    found = ds.current_document_root(database_path=database, registry=other_computer, drives=[tmp_path / "H"])

    assert found == (tmp_path / "H" / "Example Shop ERP").resolve()
    assert other_computer.get(ds.load_root_setting(database).root_id) == found
    with pytest.raises(ds.DocumentRootUnavailable):
        ds.current_document_root(
            database_path=database,
            registry=ds.DocumentRootRegistry(tmp_path / "pc3" / "r.json"),
            drives=[tmp_path / "G"],
        )
    assert root.name == found.name


def test_current_root_is_found_on_a_share_mapped_straight_to_the_root(tmp_path):
    database = _database(tmp_path)
    ds.setup_document_root(tmp_path / "G" / "Example Shop ERP", database_path=database, registry=_registry(tmp_path))
    # Another PC maps the shared root itself as a drive, e.g. "Z:\" is "Example Shop ERP".
    os.rename(tmp_path / "G" / "Example Shop ERP", tmp_path / "Z")
    other_computer = ds.DocumentRootRegistry(tmp_path / "pc2" / "document_roots.json")

    found = ds.current_document_root(database_path=database, registry=other_computer, drives=[tmp_path / "Z"])

    assert found == (tmp_path / "Z").resolve()


def test_locate_accepts_matching_root_and_records_rename(tmp_path):
    database = _database(tmp_path)
    registry = _registry(tmp_path)
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database, registry=registry)
    renamed = tmp_path / "ERP Documents"
    os.rename(root, renamed)

    assert ds.locate_root_manually(renamed, database_path=database, registry=registry) == renamed.resolve()
    assert ds.load_root_setting(database).name == "ERP Documents"
    assert registry.get(ds.load_root_setting(database).root_id) == renamed.resolve()


def test_locate_rejects_other_database_and_marks_unmarked_only_on_request(tmp_path):
    database = _database(tmp_path)
    registry = _registry(tmp_path)
    ds.setup_document_root(tmp_path / "ERP", database_path=database, registry=registry)
    foreign = ds.create_document_root(tmp_path / "Foreign", "someone-else")
    blank = tmp_path / "Restored"
    blank.mkdir()

    with pytest.raises(ds.DocumentStoreError, match="different database"):
        ds.locate_root_manually(foreign, database_path=database, registry=registry)
    with pytest.raises(ds.DocumentRootUnmarked):
        ds.locate_root_manually(blank, database_path=database, registry=registry)
    assert ds.read_root_marker(blank) is None
    with pytest.raises(ds.DocumentStoreError, match="does not exist"):
        ds.locate_root_manually(tmp_path / "missing", database_path=database, registry=registry)

    ds.locate_root_manually(blank, database_path=database, registry=registry, mark_if_unmarked=True)
    assert ds.read_root_marker(blank).root_id == ds.load_root_setting(database).root_id


def test_server_workspace_locate_only_remembers_the_marked_root_on_this_computer(tmp_path):
    database = _database(tmp_path)
    root = ds.setup_document_root(tmp_path / "ERP", database_path=database, registry=_registry(tmp_path))
    setting = ds.load_root_setting(database)
    mapped = tmp_path / "Mapped as Z"
    os.rename(root, mapped)
    blank = tmp_path / "Restored"
    blank.mkdir()
    this_computer = ds.DocumentRootRegistry(tmp_path / "pc2" / "document_roots.json")

    with pytest.raises(ds.DocumentStoreError, match="the server PC set up") as raised:
        ds.locate_root_manually(
            blank, database_path=database, registry=this_computer, mark_if_unmarked=True, this_computer_only=True,
        )
    assert not isinstance(raised.value, ds.DocumentRootUnmarked)
    assert ds.read_root_marker(blank) is None

    located = ds.locate_root_manually(mapped, database_path=database, registry=this_computer, this_computer_only=True)

    assert located == mapped.resolve()
    assert this_computer.get(setting.root_id) == mapped.resolve()
    # The shared name stays as the server PC set it, so other PCs still search for "ERP".
    assert ds.load_root_setting(database) == setting


def test_locate_requires_configured_database(tmp_path):
    database = _database(tmp_path)
    with pytest.raises(ds.DocumentRootNotConfigured):
        ds.locate_root_manually(tmp_path, database_path=database, registry=_registry(tmp_path))


@pytest.mark.skipif(os.name != "nt", reason="Windows Explorer command line")
def test_show_in_file_manager_quotes_only_the_path_for_explorer(tmp_path, monkeypatch):
    import subprocess

    from qms_common import documents

    target = tmp_path / "Open ERP - Blanket Travelers" / "TEMP TRAVELER A.pdf"
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda command, *a, **k: calls.append(command))
    documents.show_in_file_manager(target)
    assert calls == [f'explorer /select,"{target.resolve()}"']
