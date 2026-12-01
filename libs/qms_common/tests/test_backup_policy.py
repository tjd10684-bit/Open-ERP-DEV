"""Backup policy: retention tiers, mirror validation, and pruning."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from qms_common.backup_policy import (
    BackupPolicy,
    backups_enabled,
    get_backup_policy,
    mirror_snapshot,
    prune_snapshots,
    save_backup_policy,
    snapshots_to_keep,
)
from qms_common.database import DatabaseError, configure_database, create_database_file


@pytest.fixture
def database(tmp_path):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    configure_database(path)
    yield path
    configure_database(None)


def _folder(root: Path, stamp: datetime) -> Path:
    folder = root / stamp.strftime("%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    return folder


def test_policy_defaults_when_nothing_saved(database):
    policy = get_backup_policy(database)
    assert policy.enabled
    assert policy.keep_all_hours == 48
    assert policy.keep_daily_days == 14
    assert policy.keep_weekly_weeks == 8
    assert policy.keep_monthly
    assert policy.mirror_locations() == []
    assert backups_enabled(database)


def test_policy_round_trips_and_is_sanitized(database):
    save_backup_policy(
        BackupPolicy(enabled=False, keep_all_hours=99999, keep_daily_days=0, keep_weekly_weeks=4),
        database,
    )
    loaded = get_backup_policy(database)
    assert not loaded.enabled
    assert not backups_enabled(database)
    assert loaded.keep_all_hours == 24 * 30  # clamped
    assert loaded.keep_daily_days == 1       # clamped
    assert loaded.keep_weekly_weeks == 4


def test_second_location_must_not_share_the_database_drive(database, monkeypatch):
    monkeypatch.setattr("qms_common.backup_policy._drive_anchor", lambda p: str(p)[:1].lower())
    with pytest.raises(DatabaseError, match="different drive"):
        save_backup_policy(BackupPolicy(second_location=str(database.parent / "elsewhere")), database)


def test_offsite_location_rejects_a_local_drive(database, monkeypatch):
    monkeypatch.setattr("qms_common.backup_policy._is_local_fixed", lambda p: True)
    with pytest.raises(DatabaseError, match="off this computer"):
        save_backup_policy(BackupPolicy(offsite_location="D:\\backups"), database)
    # A network share passes.
    monkeypatch.setattr("qms_common.backup_policy._is_local_fixed", lambda p: False)
    save_backup_policy(BackupPolicy(offsite_location="\\\\NAS\\erp-backups"), database)


def test_offsite_toggle_disables_the_tier(database, monkeypatch):
    monkeypatch.setattr("qms_common.backup_policy._is_local_fixed", lambda p: False)
    policy = save_backup_policy(
        BackupPolicy(offsite_location="\\\\NAS\\erp", offsite_enabled=False), database
    )
    assert policy.mirror_locations() == []


def test_retention_tiers_keep_the_right_snapshots(tmp_path):
    now = datetime(2026, 10, 31, 12, 0, 0)
    policy = BackupPolicy(keep_all_hours=48, keep_daily_days=14, keep_weekly_weeks=8, keep_monthly=True)
    folders = []
    # Every 6 hours for the last 3 days: the last 48h all survive, day 3 thins to one.
    for hours_ago in range(0, 72, 6):
        folders.append(_folder(tmp_path, now - timedelta(hours=hours_ago)))
    # One per day, 4-20 days back: days 4-14 survive, 15-20 fall into the weekly tier.
    for days_ago in range(4, 21):
        folders.append(_folder(tmp_path, now - timedelta(days=days_ago)))
    # One per week, 3-12 weeks back: weeks 3-8 survive, 9-12 fall into the monthly tier.
    for weeks_ago in range(3, 13):
        folders.append(_folder(tmp_path, now - timedelta(weeks=weeks_ago)))
    # One per month, 6 months back: all survive.
    for months_ago in range(1, 7):
        folders.append(_folder(tmp_path, now - timedelta(days=30 * months_ago)))
    named = tmp_path / "TRANSFER-REVIEWED-HISTORY-2026-10-15"
    named.mkdir()
    folders.append(named)

    keep = snapshots_to_keep(folders, policy, now)

    assert named in keep  # named snapshots are exempt
    recent = [f for f in folders if _stamp(f) and (now - _stamp(f)) < timedelta(hours=48)]
    assert len(recent) == 8 and all(f in keep for f in recent)  # everything inside 48h survives
    daily = [f for f in folders if _stamp(f) and timedelta(days=4) <= (now - _stamp(f)) <= timedelta(days=14)]
    assert all(f in keep for f in daily)  # one per day, days 4-14
    # Pruning actually removed the dense older ones.
    assert len(keep) < len(folders)
    # The oldest monthly snapshot survives.
    six_months = tmp_path / (now - timedelta(days=180)).strftime("%Y%m%d-%H%M%S-%f")
    assert six_months in keep


def _stamp(folder: Path) -> datetime | None:
    try:
        return datetime.strptime(folder.name, "%Y%m%d-%H%M%S-%f")
    except ValueError:
        return None


def test_prune_snapshots_deletes_only_expired(tmp_path):
    now = datetime.now()
    policy = BackupPolicy(keep_all_hours=1, keep_daily_days=1, keep_weekly_weeks=1, keep_monthly=False)
    fresh = _folder(tmp_path, now)
    old = _folder(tmp_path, now - timedelta(days=400))
    named = tmp_path / "BEFORE-BIG-IMPORT"
    named.mkdir()

    removed = prune_snapshots(tmp_path, policy, now)

    assert removed == 1
    assert fresh.is_dir() and named.is_dir() and not old.exists()


def test_mirror_snapshot_copies_to_configured_locations(tmp_path, database, monkeypatch):
    monkeypatch.setattr("qms_common.backup_policy._is_local_fixed", lambda p: False)
    # Pretend the database is on C: and the mirrors are each on their own drive.
    monkeypatch.setattr(
        "qms_common.backup_policy._drive_anchor",
        lambda p: "c:" if p == database else str(p),
    )
    second = tmp_path / "second"
    offsite = tmp_path / "offsite"
    policy = save_backup_policy(
        BackupPolicy(second_location=str(second), offsite_location=str(offsite)), database
    )
    snapshot = tmp_path / "20261031-120000-000000"
    snapshot.mkdir()
    (snapshot / "database.sqlite3").write_text("data", encoding="utf-8")

    failures = mirror_snapshot(snapshot, policy)

    assert failures == []
    assert (second / snapshot.name / "database.sqlite3").read_text() == "data"
    assert (offsite / snapshot.name / "database.sqlite3").read_text() == "data"


def test_mirror_snapshot_reports_but_does_not_raise_on_failure(tmp_path, database, monkeypatch):
    monkeypatch.setattr("qms_common.backup_policy._is_local_fixed", lambda p: False)
    monkeypatch.setattr(
        "qms_common.backup_policy._drive_anchor",
        lambda p: "c:" if p == database else str(p),
    )
    blocked = tmp_path / "a-file-not-a-dir"
    blocked.write_text("x", encoding="utf-8")
    policy = save_backup_policy(BackupPolicy(second_location=str(blocked / "sub")), database)
    snapshot = tmp_path / "20261031-120000-000000"
    snapshot.mkdir()
    (snapshot / "f.txt").write_text("data", encoding="utf-8")

    failures = mirror_snapshot(snapshot, policy)

    assert failures and "second drive" in failures[0]
