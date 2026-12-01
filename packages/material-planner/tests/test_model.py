import math

import pytest

from material_planner.model import (
    MATERIAL_COLORS, UNASSIGNED, MaterialPlan, PlanLine, bars_needed, material_colors, material_totals,
    plan_from_dict, plan_to_dict,
)


def line(part="P", quantity=10, cut=1.4, bar=72.0, material="", customer="Acme", **extra):
    return PlanLine(part_number=part, revision="A", customer=customer, quantity=quantity,
                    max_cut_in=cut, bar_length_in=bar, material=material, **extra)


@pytest.mark.parametrize("quantity,cut,bar", [(240, 1.4, 72), (48, 0.85, 72), (1000, 3.6, 72), (51, 1.4, 72)])
def test_single_length_matches_ceil_of_cuts_per_bar(quantity, cut, bar):
    per_bar = math.floor(bar / cut + 1e-9)
    assert bars_needed([(cut, quantity)], bar) == math.ceil(quantity / per_bar)


def test_float_tolerance_keeps_exact_fits():
    assert line(cut=1.44).cuts_per_bar == 50
    assert line(cut=0.6).cuts_per_bar == 120
    assert line(cut=72).cuts_per_bar == 1
    assert bars_needed([(0.6, 120)], 72) == 1


def test_mixed_lengths_fill_drop_of_longer_cuts():
    # 3 x 20 in leaves 12 in per bar; the 6 in cuts fill it before a new bar is started.
    assert bars_needed([(20, 6), (6, 4)], 72) == 2
    assert bars_needed([(20, 6), (6, 5)], 72) == 3


@pytest.mark.parametrize("cuts,bar,message", [
    ([(80, 1)], 72, "longer than the bar"), ([(0, 1)], 72, "Max cut"), ([(1, 1)], 0, "Bar length"),
])
def test_bars_needed_rejects_impossible_input(cuts, bar, message):
    with pytest.raises(ValueError, match=message):
        bars_needed(cuts, bar)


@pytest.mark.parametrize("kwargs", [{"quantity": 0}, {"quantity": 1.5}, {"quantity": True},
                                    {"cut": -1}, {"bar": float("nan")}])
def test_invalid_lines_are_refused(kwargs):
    with pytest.raises(ValueError):
        line(**kwargs)


def test_material_totals_merge_split_and_one_unassigned_row():
    lines = [
        line("D", 7), line("A", 100, material="1018 CRS 1/2 RD"), line("B", 2, cut=3.6, material=" 1018 crs  1/2 rd"),
        line("C", 5, material="1018 CRS 1/2 RD", bar=144), line("E", 3, cut=0.85),
    ]
    totals = material_totals(lines)
    assert [(total.material, total.bar_length_in) for total in totals] == [
        ("1018 CRS 1/2 RD", 72), ("1018 CRS 1/2 RD", 144), (UNASSIGNED, 72),
    ]
    merged = totals[0]
    assert [item.part_number for item in merged.lines] == ["A", "B"]
    assert merged.quantity == 102 and merged.max_cuts == [1.4, 3.6]
    assert merged.total_in == pytest.approx(147.2)
    assert merged.bars == 3 and merged.bar_feet == 18 and merged.drop_in == pytest.approx(68.8)
    assert totals[1].bars == 1
    unassigned = totals[2]
    assert not unassigned.assigned and [item.part_number for item in unassigned.lines] == ["D", "E"]
    assert unassigned.bars is None and unassigned.problems() == ["Assign a material"]
    assert unassigned.total_in == pytest.approx(7 * 1.4 + 3 * 0.85)


def test_material_colors_follow_first_appearance_and_ignore_case():
    lines = [line("A"), line("B", material="Steel"), line("C", material="Brass"), line("D", material=" steel ")]
    assert material_colors(lines) == {"steel": MATERIAL_COLORS[0], "brass": MATERIAL_COLORS[1]}


def test_missing_lengths_block_bar_count_and_are_reported():
    total = material_totals([line("A", cut=0, material="Steel")])[0]
    assert total.bars is None and total.drop_in is None
    assert total.problems() == ["A: Max cut missing"]
    assert line(cut=80).problems() == ["Max cut is longer than the bar"]


def test_plan_dict_round_trip():
    plan = MaterialPlan(name="Plan", notes="n", lines=[line("A", material="Steel", source="Blanket PO 1",
                                                            stock_note="MMC 89075K17 >> 6FT")])
    restored = plan_from_dict(plan_to_dict(plan))
    assert restored == plan and restored.sources() == ["Blanket PO 1"]


def test_bar_override_packs_every_line_of_the_material_into_the_bulk_bar():
    lines = [
        PlanLine(part_number="A", quantity=51, max_cut_in=1.4, bar_length_in=72, material="316L 3/4 SQ"),
        PlanLine(part_number="B", quantity=10, max_cut_in=0.85, bar_length_in=144, material="316l  3/4 sq"),
        PlanLine(part_number="C", quantity=4, max_cut_in=2, bar_length_in=0, material="Brass"),
        PlanLine(part_number="D", quantity=4, max_cut_in=13, bar_length_in=72, material="Brass"),
    ]
    plain = material_totals(lines)
    assert [(total.material, total.bar_length_in) for total in plain] == [
        ("316L 3/4 SQ", 72), ("316l 3/4 sq", 144), ("Brass", 0), ("Brass", 72),
    ]
    totals = material_totals(lines, {"316l 3/4 sq": 144, "brass": 12})
    steel, brass = totals
    assert steel.overridden and steel.bar_length_in == 144 and steel.part_builder_lengths == [72, 144]
    assert [line.part_number for line in steel.lines] == ["A", "B"]
    assert steel.bars == bars_needed([(1.4, 51), (0.85, 10)], 144) == 1
    assert steel.cuts_per_bar(lines[0]) == 102 and lines[0].cuts_per_bar == 51
    assert brass.lines == lines[2:] and brass.bars is None
    assert brass.problems() == ["D: Max cut is longer than the bar"]
    assert material_totals(lines[2:3], {"brass": 12})[0].bars == 1


def test_plan_bar_overrides_are_normalized_validated_and_round_trip():
    plan = MaterialPlan(lines=[PlanLine(material="Steel")], bar_overrides={" STEEL ": 144, "gone": 72})
    assert plan.bar_overrides == {"steel": 144.0, "gone": 72.0}
    assert plan.used_bar_overrides() == {"steel": 144.0}
    assert plan_from_dict(plan_to_dict(plan)).bar_overrides == {"steel": 144.0}
    with pytest.raises(ValueError, match="greater than zero"):
        MaterialPlan(bar_overrides={"steel": 0})
