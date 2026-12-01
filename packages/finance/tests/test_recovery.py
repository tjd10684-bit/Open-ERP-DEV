import json
import sqlite3
from decimal import Decimal

import pytest

from finance.finance_model import Adjustment
from finance.persistence import ScenarioStore
from master_front_end.recovery import restore_database_from_exports
from qms_common import database
from qms_common.database import DatabaseError, create_recovery_snapshot


def test_finance_recovery_preserves_planning_and_category_identities(selected_database, tmp_path, monkeypatch):
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    scenario.monthly_revenue = Decimal("123.45")
    scenario.start_month = 1
    scenario.adjustments = [Adjustment("Synthetic anticipated order", 12, amount=Decimal("10000"))]
    ScenarioStore.save(scenario)
    snapshot = create_recovery_snapshot(selected_database)
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "finance" in manifest["modules"]
    export = json.loads((snapshot / "finance.json").read_text(encoding="utf-8"))
    assert export["tables"]["finance_scenarios"][0]["monthly_revenue"] == "123.45"
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    monkeypatch.setattr(database, "_database_path", target)
    assert ScenarioStore.load(scenario.entity_id) == scenario
    assert len(ScenarioStore.list_summaries()) == 1
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


@pytest.mark.parametrize("missing", ["finance_budget_items", "finance_scenarios", "finance_adjustments"])
def test_finance_recovery_rejects_partial_export(selected_database, tmp_path, missing):
    ScenarioStore.list_summaries()
    snapshot = create_recovery_snapshot(selected_database)
    path = snapshot / "finance.json"
    export = json.loads(path.read_text(encoding="utf-8"))
    export["tables"].pop(missing)
    path.write_text(json.dumps(export), encoding="utf-8")
    target = tmp_path / "restored.sqlite3"
    with pytest.raises(DatabaseError, match="Finance export is missing required tables"):
        restore_database_from_exports(target, snapshot)
    assert not target.exists()


def test_finance_recovery_rejects_missing_manifested_file(selected_database, tmp_path):
    ScenarioStore.list_summaries()
    snapshot = create_recovery_snapshot(selected_database)
    (snapshot / "finance.json").unlink()
    with pytest.raises(DatabaseError, match="finance.json"):
        restore_database_from_exports(tmp_path / "restored.sqlite3", snapshot)


def test_pre_finance_snapshot_seeds_on_first_open_only(transactions, selected_database, tmp_path, monkeypatch):
    snapshot = create_recovery_snapshot(selected_database)
    assert not (snapshot / "finance.json").exists()
    target = tmp_path / "restored.sqlite3"
    restore_database_from_exports(target, snapshot)
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT COUNT(*) FROM finance_scenarios").fetchone()[0] == 0
    monkeypatch.setattr(database, "_database_path", target)
    scenario = ScenarioStore.load(ScenarioStore.list_summaries()[0]["id"])
    assert [item.name for item in scenario.budgets] == ["Website", "Email", "Software", "Rent", "Salary", "Employee"]
    assert len(ScenarioStore.list_summaries()) == 1


def test_repeated_restore_of_unopened_finance_still_seeds(transactions, selected_database, tmp_path, monkeypatch):
    first = tmp_path / "first.sqlite3"
    restore_database_from_exports(first, create_recovery_snapshot(selected_database))
    snapshot = create_recovery_snapshot(first)
    assert (snapshot / "finance.json").exists()
    second = tmp_path / "second.sqlite3"
    restore_database_from_exports(second, snapshot)
    monkeypatch.setattr(database, "_database_path", second)
    assert len(ScenarioStore.list_summaries()) == 1
