import json

import pytest

from qms_common import database, sync_guard
from qms_common.database import create_database_file, create_recovery_snapshot, open_connection


@pytest.fixture
def db(tmp_path):
    return create_database_file(tmp_path / "Shop.sqlite3")


def _as_machine(monkeypatch, name):
    monkeypatch.setattr(sync_guard, "machine_name", lambda: name)


def _write_some_data(path):
    with open_connection(path) as connection:
        connection.execute("INSERT INTO suite_metadata (key, value) VALUES ('note', 'work')")


def test_a_database_never_stamped_anywhere_is_not_stale(db):
    assert sync_guard.check_stale(db) is None


def test_a_stamp_written_here_is_current_and_sits_in_the_database_and_beside_it(db, monkeypatch):
    _as_machine(monkeypatch, "SHOP-PC")
    stamp = sync_guard.write_stamp(db)

    assert stamp.counter == 1
    assert sync_guard.database_stamp(db) == stamp
    assert sync_guard.sidecar_stamp(db) == stamp
    assert sync_guard.check_stale(db) is None


def test_a_newer_stamp_from_another_computer_marks_this_copy_stale(db, monkeypatch):
    _as_machine(monkeypatch, "SHOP-PC")
    sync_guard.write_stamp(db)
    newer = sync_guard.SaveStamp(2, "2026-12-14T15:00:00+00:00", "OFFICE-PC")
    sync_guard.stamp_path(db).write_text(newer.to_json(), encoding="utf-8")

    stale = sync_guard.check_stale(db)

    assert stale is not None
    assert stale.newer.machine == "OFFICE-PC"
    assert stale.current.counter == 1


def test_a_database_without_a_stamp_is_stale_when_the_sidecar_has_one(db):
    sync_guard.stamp_path(db).write_text(
        sync_guard.SaveStamp(1, "2026-12-14T15:00:00+00:00", "OFFICE-PC").to_json(), encoding="utf-8"
    )

    stale = sync_guard.check_stale(db)

    assert stale is not None and stale.current is None


def test_recovery_snapshots_carry_the_stamp_and_a_newer_one_marks_the_copy_stale(db, monkeypatch):
    monkeypatch.setattr(database, "_maintain_backups", lambda *_args: None)
    _as_machine(monkeypatch, "OFFICE-PC")
    sync_guard.write_stamp(db)
    snapshot = create_recovery_snapshot(db)
    with open_connection(db) as connection:
        connection.execute("DELETE FROM suite_metadata WHERE key=?", (sync_guard.STAMP_KEY,))
    sync_guard.stamp_path(db).unlink()

    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["save_stamp"]["machine"] == "OFFICE-PC"
    assert sync_guard.check_stale(db).newer.machine == "OFFICE-PC"


def test_a_session_with_no_changes_does_not_stamp(db):
    session = sync_guard.SyncSession(db)

    assert session.stamp_if_changed() is None
    assert not sync_guard.stamp_path(db).exists()


def test_a_session_that_changed_the_database_stamps_it_once(db):
    session = sync_guard.SyncSession(db)
    _write_some_data(db)

    first = session.stamp_if_changed()

    assert first is not None and first.counter == 1
    assert session.stamp_if_changed() is None


def test_a_new_stamp_counts_on_from_the_newest_known_stamp(db):
    sync_guard.stamp_path(db).write_text(
        sync_guard.SaveStamp(7, "2026-12-14T15:00:00+00:00", "OFFICE-PC").to_json(), encoding="utf-8"
    )

    stamp = sync_guard.begin_session(db, adopt=True).stamp()

    assert stamp.counter == 9
    assert sync_guard.check_stale(db) is None
    sync_guard.end_session()


def test_in_use_marker_warns_only_about_another_computer(db, monkeypatch):
    _as_machine(monkeypatch, "OFFICE-PC")
    sync_guard.begin_session(db)
    assert sync_guard.open_elsewhere(db) is None

    _as_machine(monkeypatch, "SHOP-PC")
    marker = sync_guard.open_elsewhere(db)
    assert marker is not None and marker.machine == "OFFICE-PC"

    sync_guard.end_session()
    assert sync_guard.in_use_path(db).exists(), "another computer's marker must be left alone"

    _as_machine(monkeypatch, "OFFICE-PC")
    sync_guard.begin_session(db)
    sync_guard.end_session()
    assert not sync_guard.in_use_path(db).exists()


def test_stamping_without_a_session_does_nothing():
    assert sync_guard.stamp_if_changed() is None
