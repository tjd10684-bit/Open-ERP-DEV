from datetime import date, timedelta

import pytest

from job_traveler.stock_check import COVERS, NONE, PARTIAL, stock_status
from job_traveler.stock_dialog import parse_count

TODAY = date(2026, 11, 30)


def counts(stock, checked="2026-11-25"):
    return {("example", "p-1", "a"): (stock, checked)}


def status(counts_, quantity=10, today=TODAY):
    return stock_status(counts_, " Example ", "P-1", "a", quantity, today)


def test_levels_and_texts_match_part_case_insensitively():
    assert status(counts(10)).level == COVERS
    assert status(counts(25)).message.endswith("covers all 10.")
    partial = status(counts(4))
    assert partial.level == PARTIAL
    assert partial.column_text == "4 - part"
    assert "covers 4 of 10" in partial.message
    assert status(counts(0)).level == NONE
    assert status(counts(0)).column_text == "0"


def test_part_never_counted_is_not_confused_with_zero():
    result = status({})
    assert result.stock is None and result.level == NONE
    assert result.column_text == "No count"
    assert "no count recorded" in result.message
    assert not result.stale
    assert status(counts(5)).stock == 5
    assert stock_status(counts(5), "Example", "P-1", "B", 10, TODAY).stock is None


@pytest.mark.parametrize("age, stale", [(30, False), (31, True)])
def test_old_counts_are_flagged_after_thirty_days(age, stale):
    result = status(counts(10, (TODAY - timedelta(days=age)).isoformat()))
    assert result.stale is stale
    assert ("(old)" in result.column_text) is stale
    assert (f"{age} days old" in result.message) is stale


def test_undated_count_is_flagged():
    result = status(counts(10, ""))
    assert result.stale and "undated" in result.message


def test_parse_count():
    assert parse_count(" 1,200 ") == 1200
    assert parse_count("") is None
    for bad in ("-1", "abc", "2.5"):
        with pytest.raises(ValueError):
            parse_count(bad)
