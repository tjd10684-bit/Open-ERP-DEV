import copy
import math

import pytest

from qms_common.database import open_connection
from tooling_library.churn import ChurnProfile, WearLine, duration_minutes
from tooling_library.churn_store import ChurnProfileStore
from tooling_library.model import SupplierPrice, ToolItem
from tooling_library.persistence import ToolingStore


def profile():
    return ChurnProfile(name="Sampleton standard milling", op_type="Mill", fusion_total_minutes=5, lines=[
        WearLine(description="End mill", unit_cost=30, life_minutes=600, fusion_minutes=4),
        WearLine(description="Drill", unit_cost=45, life_minutes=900, fusion_minutes=0.5),
    ])


def test_fusion_percentages_scale_to_actual_part_time():
    estimate = profile()
    estimate.calculate_percentages()
    assert [line.usage_percent for line in estimate.lines] == [80, 10]
    assert estimate.lines[0].tool_minutes(7) == pytest.approx(5.6)
    assert estimate.lines[0].life_fraction(7) == pytest.approx(5.6 / 600)
    assert estimate.lines[0].cost(7) == pytest.approx(0.28)
    assert estimate.cost(7) == pytest.approx(0.315)
    assert estimate.cost(8) == pytest.approx(0.36)
    assert estimate.fusion_total_minutes == 5


def test_manual_percentages_are_not_recomputed_when_costing():
    estimate = profile()
    estimate.calculate_percentages()
    estimate.lines[0].usage_percent = 60
    assert estimate.lines[0].tool_minutes(7) == pytest.approx(4.2)
    assert estimate.lines[0].usage_percent == 60


def test_insert_edges_and_number_replaced_together():
    line = WearLine(description="Insert", unit_cost=8, quantity=4, usable_edges=4,
                    life_minutes=600, usage_percent=80)
    assert line.cost(15) == pytest.approx(4 * 8 * 12 / (600 * 4))
    assert line.cost(15) == pytest.approx(0.16)


def test_calculator_keeps_untimed_percentages_and_does_not_partially_mutate():
    estimate = profile()
    estimate.lines[1].fusion_minutes = None
    estimate.lines[1].usage_percent = 10
    estimate.calculate_percentages()
    assert [line.usage_percent for line in estimate.lines] == [80, 10]
    estimate.fusion_total_minutes = 4
    old = copy.deepcopy(estimate.lines)
    with pytest.raises(ValueError, match="exceeds 100"):
        estimate.calculate_percentages()
    assert estimate.lines == old


@pytest.mark.parametrize(("field", "value"), [
    ("unit_cost", None), ("unit_cost", -1), ("unit_cost", math.nan), ("unit_cost", math.inf),
    ("life_minutes", None), ("life_minutes", 0), ("life_minutes", -1),
    ("usage_percent", -1), ("usage_percent", 101), ("usage_percent", math.nan),
    ("fusion_minutes", -1), ("fusion_minutes", math.inf), ("quantity", 0), ("quantity", 1.5),
    ("usable_edges", 0), ("usable_edges", True),
])
def test_invalid_wear_inputs_are_rejected(field, value):
    line = WearLine(description="Cutter", unit_cost=30, life_minutes=600, usage_percent=80)
    setattr(line, field, value)
    with pytest.raises(ValueError):
        line.cost(7)


@pytest.mark.parametrize(("value", "unit", "expected"), [
    ("1.5", "Hours", 90), ("10", "Minutes", 10), ("0", "Minutes", 0),
])
def test_duration_units(value, unit, expected):
    assert duration_minutes(value, unit) == expected


@pytest.mark.parametrize("value", ["", "bad", "-1", "nan", "inf"])
def test_invalid_durations(value):
    with pytest.raises(ValueError):
        duration_minutes(value)


def test_empty_optional_duration():
    assert duration_minutes("", optional=True) is None


def test_profiles_round_trip_and_remain_snapshots(selected_database):
    item = ToolItem(description="End mill", pack_qty=2, suppliers=[
        SupplierPrice(supplier="Shop", supplier_part="EM-1", price=60),
    ])
    ToolingStore.save_item(item)
    estimate = profile()
    estimate.lines[0] = WearLine.from_item(item)
    estimate.lines[0].life_minutes = 600
    estimate.lines[0].fusion_minutes = 4
    estimate.calculate_percentages()
    ChurnProfileStore.save(estimate)
    assert ChurnProfileStore.profiles() == [estimate]
    assert ChurnProfile.from_dict(estimate.to_dict()) == estimate
    item.suppliers[0].price = 100
    ToolingStore.save_item(item)
    assert ChurnProfileStore.profiles()[0].lines[0].unit_cost == 30
    ToolingStore.delete_item(item.entity_id)
    assert ChurnProfileStore.profiles()[0].lines[0].description == "End mill"
    ChurnProfileStore.delete(estimate.entity_id)
    assert ChurnProfileStore.profiles() == []
    with open_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM tooling_churn_lines").fetchone()[0] == 0


def test_invalid_profile_does_not_overwrite_existing(selected_database):
    estimate = profile()
    estimate.calculate_percentages()
    ChurnProfileStore.save(estimate)
    bad = copy.deepcopy(estimate)
    bad.lines[1].usage_percent = 50
    with pytest.raises(ValueError, match="more than 100"):
        ChurnProfileStore.save(bad)
    assert ChurnProfileStore.profiles() == [estimate]


def test_calculator_requires_positive_total_and_tool_time():
    estimate = profile()
    estimate.fusion_total_minutes = None
    with pytest.raises(ValueError, match="total program"):
        estimate.calculate_percentages()
    estimate.fusion_total_minutes = 0
    with pytest.raises(ValueError):
        estimate.calculate_percentages()
    estimate.fusion_total_minutes = 5
    for line in estimate.lines:
        line.fusion_minutes = None
    with pytest.raises(ValueError, match="at least one"):
        estimate.calculate_percentages()
