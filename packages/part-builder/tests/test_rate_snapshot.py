import tkinter as tk
from contextlib import nullcontext
from dataclasses import replace
from time import perf_counter

import pytest

from part_builder.gui import PartBuilderFrame
from part_builder.operation_rates import OperationRates
from part_builder.part_model import OperationLine, PartBuild
from qms_common import database


def test_rate_snapshot_reads_once_and_expires_even_after_error(tmp_path, monkeypatch):
    rates = OperationRates(tmp_path / "rates.json")
    shop_rate, operations = rates.load()
    calls = []
    original = rates._load_json

    def tracked():
        calls.append(True)
        return original()
    monkeypatch.setattr(rates, "_load_json", tracked)
    with pytest.raises(ValueError, match="Synthetic"):
        with rates.snapshot():
            for _ in range(50):
                assert rates.get_rate("Turn") is not None
                rates.cost_per_min("Mill")
            with rates.snapshot():
                rates.get_names()
            assert len(calls) == 1
            raise ValueError("Synthetic failure")
    rates.save(shop_rate, [replace(op, shop_rate_ratio=2) if op.name == "Turn" else op for op in operations])
    assert rates.get_rate("Turn").shop_rate_ratio == 2
    assert len(calls) == 2


def test_part_refresh_reads_rates_once_per_action(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "settings"))
    monkeypatch.setattr(database, "_database_path", database.create_database_file(tmp_path / "test.sqlite3"))
    root = tk.Tk()
    root.withdraw()
    try:
        frame = PartBuilderFrame(root)
        frame.part_build = PartBuild(part_number="SYNTHETIC", operation_lines=[
            OperationLine("Turn", f"Pass {index}", 2) for index in range(10)
        ])
        calls = []
        original = frame.rates._load_database
        def tracked():
            calls.append(True)
            return original()
        monkeypatch.setattr(frame.rates, "_load_database", tracked)
        snapshot = frame.rates.snapshot
        monkeypatch.setattr(frame.rates, "snapshot", lambda: nullcontext(frame.rates))
        started = perf_counter()
        frame._refresh_operations()
        baseline_seconds = perf_counter() - started
        baseline_calls = len(calls)
        baseline_rows = [frame.op_tree.item(row, "values") for row in frame.op_tree.get_children()]
        assert baseline_calls > 10
        calls.clear()
        monkeypatch.setattr(frame.rates, "snapshot", snapshot)
        started = perf_counter()
        frame._refresh_operations()
        optimized_seconds = perf_counter() - started
        print(f"\n10 operations redraw: rates loaded {baseline_calls} -> {len(calls)}; "
              f"{baseline_seconds:.3f}s -> {optimized_seconds:.3f}s")
        assert len(calls) == 1
        assert [frame.op_tree.item(row, "values") for row in frame.op_tree.get_children()] == baseline_rows
        frame._refresh_expenses()
        assert len(calls) == 2
        frame._refresh_part_cost()
        assert len(calls) == 3
    finally:
        root.destroy()
