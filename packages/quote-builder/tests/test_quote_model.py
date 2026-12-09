from datetime import date
from decimal import Decimal

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file, open_connection
from part_builder.part_model import PartBuild
from part_builder.persistence import PartBuildStore
from quote_builder.persistence import QuoteStore, ensure_schema
from quote_builder.quote_model import (
    MARKUP_REFERENCE_PERCENTAGES,
    QUANTITY_PRESETS,
    QuantityTier,
    Quote,
    ServiceOperationSnapshot,
    default_requested_date,
)


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def test_quantity_tier_price_each_rounds_up_to_next_half_dollar():
    tier = QuantityTier(quantity=10, markup_percent=15)
    # 23.50 * 1.15 = 27.025 -> rounds up to 27.50
    assert tier.price_each(23.50) == 27.50


@pytest.mark.parametrize(
    ("part_cost", "markup", "expected"),
    [
        (23.50, 0, 23.50),  # Already on an increment
        (23.51, 0, 24.00),  # Just above an increment
        (23.00, 0, 23.00),  # Exact lower increment remains unchanged
        (23.00, 1, 23.50),  # Markup result rounds up
        (0.01, 0, 0.50),
    ],
)
def test_quantity_tier_price_each_rounds_up_to_nearest_half_dollar(part_cost, markup, expected):
    tier = QuantityTier(quantity=1, markup_percent=markup)
    assert tier.price_each(part_cost) == expected


def test_quantity_markup_applies_only_to_value_add_before_other_charges():
    tier = QuantityTier(quantity=1, markup_percent=200)

    # $2.70 value-add x 3, plus $6.946 in already-marked-up charges = $15.046,
    # which rounds upward to the next half-dollar.
    assert tier.price_each(2.70, 6.946) == 15.50


def test_service_operation_charges_the_minimum_at_low_quantity():
    # $200 minimum charge, $1 minimum cost: at Q=1 the minimum charge is the binding floor.
    service = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=1, markup=1.0)
    tier = QuantityTier(quantity=1, markup_percent=0)

    assert tier.price_each(0.0, 0.0, [service]) == 200.0


def test_service_operation_spreads_the_minimum_charge_across_quantity():
    # At Q=3, $200 / 3 = $66.67/unit before rounding - still above the $1 minimum cost.
    service = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=1, markup=1.0)
    tier = QuantityTier(quantity=3, markup_percent=0)

    assert tier.price_each(0.0, 0.0, [service]) == 67.0


def test_service_operation_falls_back_to_minimum_cost_at_high_quantity():
    # At Q=207, 200/207 ~= $0.966/unit < the $1 minimum cost, so the $1 floor applies instead:
    # total cost is 200 (min charge) + 7 x 1 (min cost) = 207, i.e. $1.00/unit.
    service = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=1, markup=1.0)
    tier = QuantityTier(quantity=207, markup_percent=0)

    assert tier.price_each(0.0, 0.0, [service]) == 1.0


def test_service_operation_markup_applies_after_the_floor_calculation():
    service = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=0, markup=1.2)
    tier = QuantityTier(quantity=1, markup_percent=0)

    # $200 floor x 1.2 markup = $240, already on a $0.50 increment.
    assert tier.price_each(0.0, 0.0, [service]) == 240.0


def test_service_operations_are_independent_per_line_not_pooled():
    # Two lines of the same Service Op Type each get their own $200 floor at this quantity,
    # rather than sharing a single pooled minimum charge.
    service_a = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=0, markup=1.0)
    service_b = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=0, markup=1.0)
    tier = QuantityTier(quantity=1, markup_percent=0)

    assert tier.price_each(0.0, 0.0, [service_a, service_b]) == 400.0


def test_service_operation_cost_is_added_on_top_of_value_add_and_other_charges():
    service = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=0, markup=1.0)
    tier = QuantityTier(quantity=1, markup_percent=100)

    # $2.70 value-add x 2 (100% markup) = $5.40, plus $6.95 other charges, plus $200 service.
    assert tier.price_each(2.70, 6.95, [service]) == pytest.approx(212.5)


def test_tier_cost_spreads_service_minimums_without_any_markup():
    service = ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=1, markup=1.2)
    quote = Quote(value_add_cost_snapshot=7.20, non_value_add_cost_snapshot=4.60, service_operations=[service])

    # $11.80 build cost plus the $200 minimum at Q=1, or the $1 floor once Q=207 outgrows it.
    assert quote.tier_cost(QuantityTier(1, 200)) == Decimal("211.80")
    assert quote.tier_cost(QuantityTier(207, 40)) == Decimal("12.80")


def test_quote_service_operations_round_trip_through_dict():
    quote = Quote(
        service_operations=[
            ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=1, markup=1.2)
        ]
    )

    restored = Quote.from_dict(quote.to_dict())

    assert len(restored.service_operations) == 1
    restored_service = restored.service_operations[0]
    assert restored_service.op_type == "Finish - Black Ox"
    assert restored_service.min_charge == pytest.approx(200)
    assert restored_service.min_cost == pytest.approx(1)
    assert restored_service.markup == pytest.approx(1.2)


@pytest.mark.parametrize(
    ("quantity", "expected_markup"),
    [
        (1, 200),  # Exact match at the lowest tier
        (2, 100),  # Exact match
        (4, 100),  # Between tier 2 and tier 5 -> steps down to tier 2's markup
        (5, 90),  # Exact match
        (7, 90),  # Between tier 5 and tier 10 -> steps down to tier 5's markup
        (100, 40),  # Exact match at the highest tier
        (150, 40),  # Above every tier -> clamps to the highest tier's markup
    ],
)
def test_markup_percent_for_quantity_steps_down_to_the_nearest_lower_tier(quantity, expected_markup):
    quote = Quote()  # Defaults to the Standard preset: 1/200, 2/100, 5/90, 10/75, 25/60, 50/50, 100/40
    assert quote.markup_percent_for_quantity(quantity) == expected_markup


def test_markup_percent_for_quantity_clamps_below_the_lowest_tier():
    quote = Quote(quantity_tiers=[QuantityTier(quantity=5, markup_percent=90)])
    # Quantity 1 is below every defined tier; clamp to the lowest tier's markup rather than 0.
    assert quote.markup_percent_for_quantity(1) == 90


def test_markup_percent_for_quantity_with_no_tiers_returns_zero():
    quote = Quote(quantity_tiers=[])
    assert quote.markup_percent_for_quantity(10) == 0.0


def test_price_line_item_matches_quantity_tier_price_each_at_an_exact_tier():
    quote = Quote(
        value_add_cost_snapshot=2.70,
        non_value_add_cost_snapshot=6.95,
        quantity_tiers=[QuantityTier(quantity=1, markup_percent=100)],
    )
    markup_percent, price_each, extended_price = quote.price_line_item(1)
    assert markup_percent == 100
    assert price_each == QuantityTier(quantity=1, markup_percent=100).price_each(2.70, 6.95)
    assert extended_price == pytest.approx(price_each * 1)


def test_price_line_item_extended_price_scales_with_quantity():
    quote = Quote(
        value_add_cost_snapshot=2.0,
        non_value_add_cost_snapshot=0.0,
        quantity_tiers=[QuantityTier(quantity=1, markup_percent=100), QuantityTier(quantity=10, markup_percent=50)],
    )
    # Quantity 4 steps down to tier 1's 100% markup: $2 x 2 = $4.00 each, $16.00 extended.
    markup_percent, price_each, extended_price = quote.price_line_item(4)
    assert markup_percent == 100
    assert price_each == pytest.approx(4.0)
    assert extended_price == pytest.approx(16.0)


def test_add_line_item_freezes_a_quote_line_and_leaves_tiers_untouched():
    quote = Quote(
        part_number="SMT520760",
        revision="A",
        value_add_cost_snapshot=2.0,
        non_value_add_cost_snapshot=0.0,
        quantity_tiers=[QuantityTier(quantity=1, markup_percent=200), QuantityTier(quantity=5, markup_percent=90)],
    )

    line_4 = quote.add_line_item(4)
    line_8 = quote.add_line_item(8)

    assert len(quote.line_items) == 2
    assert line_4.part_number == "SMT520760"
    assert line_4.revision == "A"
    assert line_4.quantity == 4
    assert line_8.quantity == 8
    # Both lines came from the same part at different quantities, exactly like a customer RFQ
    # asking for the same part number at two quantities as two separate quoted lines.
    assert line_4.part_number == line_8.part_number
    assert line_4.price_each != line_8.price_each

    # Mutating the staged part afterward must never change an already-added line item's numbers.
    quote.value_add_cost_snapshot = 999.0
    assert quote.line_items[0].price_each == line_4.price_each
    assert quote.line_items[1].price_each == line_8.price_each


def test_quote_line_items_round_trip_through_dict():
    quote = Quote(part_number="SMT520760", revision="A")
    quote.add_line_item(4)
    quote.add_line_item(8)

    restored = Quote.from_dict(quote.to_dict())

    assert len(restored.line_items) == 2
    assert [item.quantity for item in restored.line_items] == [4, 8]
    assert restored.line_items[0].part_number == "SMT520760"
    assert restored.line_items[0].price_each == pytest.approx(quote.line_items[0].price_each)
    assert restored.line_items[1].extended_price == pytest.approx(quote.line_items[1].extended_price)


def test_quote_defaults_to_a_standard_set_of_quantity_tiers():
    quote = Quote()
    assert [(tier.quantity, tier.markup_percent) for tier in quote.quantity_tiers] == list(
        QUANTITY_PRESETS["Standard"]
    )


def test_quantity_presets_match_workbook_high_standard_and_low_rows():
    assert QUANTITY_PRESETS == {
        "High": (
            (1, 300), (2, 250), (5, 200), (10, 100), (25, 90),
            (50, 80), (100, 60), (250, 50), (300, 40),
        ),
        "Standard": (
            (1, 200), (2, 100), (5, 90), (10, 75), (25, 60), (50, 50), (100, 40),
        ),
        "Low": (
            (1, 100), (2, 90), (5, 75), (10, 60), (25, 45),
            (50, 40), (100, 35), (150, 30), (300, 25),
        ),
    }


def test_apply_quantity_preset_applies_workbook_markups_and_preserves_matching_ids():
    quote = Quote(
        quantity_tiers=[
            QuantityTier(quantity=1, markup_percent=25),
            QuantityTier(quantity=5, markup_percent=40),
            QuantityTier(quantity=100, markup_percent=10),
            QuantityTier(quantity=500, markup_percent=5),
        ]
    )
    existing_ids = {tier.quantity: tier.entity_id for tier in quote.quantity_tiers}

    quote.apply_quantity_preset("Standard")

    assert [(tier.quantity, tier.markup_percent) for tier in quote.quantity_tiers] == list(
        QUANTITY_PRESETS["Standard"]
    )
    assert quote.quantity_tiers[0].entity_id == existing_ids[1]
    assert quote.quantity_tiers[-1].entity_id == existing_ids[100]
    assert 500 not in [tier.quantity for tier in quote.quantity_tiers]


def test_markup_reference_matches_workbook_markup_steps():
    assert MARKUP_REFERENCE_PERCENTAGES == (
        *tuple(float(value) for value in range(10, 101, 5)),
        150.0,
        200.0,
        250.0,
        300.0,
        350.0,
        400.0,
        450.0,
        500.0,
    )
    assert QuantityTier(markup_percent=10).price_each(35.45) == 39.0
    assert QuantityTier(markup_percent=500).price_each(35.45) == 213.0


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 9, 30), "2026-10-02"),  # Wednesday -> Friday
        (date(2026, 10, 2), "2026-10-06"),  # Friday -> Tuesday
        (date(2026, 10, 3), "2026-10-06"),  # Saturday -> Tuesday
        (date(2026, 10, 4), "2026-10-06"),  # Sunday -> Tuesday
    ],
)
def test_default_requested_date_is_two_business_days_later(today, expected):
    assert default_requested_date(today) == expected
    assert Quote().date_requested == default_requested_date()


def test_quote_can_keep_a_user_overridden_requested_date():
    quote = Quote(date_requested="2026-10-15")
    restored = Quote.from_dict(quote.to_dict())
    assert restored.date_requested == "2026-10-15"


def test_quote_to_dict_and_from_dict_round_trip():
    quote = Quote(
        customer="Acme Co",
        customer_code="ACME",
        quote_number="Q-1001",
        date_requested="2024-01-15",
        requested_by="J. Smith",
        part_number="ABC-123",
        revision="A",
        part_build_path="/data/part_builds/ABC-123.json",
        part_cost_snapshot=23.50,
        value_add_cost_snapshot=10.0,
        non_value_add_cost_snapshot=13.5,
        quantity_tiers=[QuantityTier(quantity=10, markup_percent=15), QuantityTier(quantity=100, markup_percent=10)],
    )

    restored = Quote.from_dict(quote.to_dict())

    assert restored.customer == quote.customer
    assert restored.customer_code == quote.customer_code
    assert restored.quote_number == quote.quote_number
    assert restored.date_requested == quote.date_requested
    assert restored.requested_by == quote.requested_by
    assert restored.part_number == quote.part_number
    assert restored.revision == quote.revision
    assert restored.part_build_path == quote.part_build_path
    assert restored.part_cost_snapshot == quote.part_cost_snapshot
    assert restored.value_add_cost_snapshot == quote.value_add_cost_snapshot
    assert restored.non_value_add_cost_snapshot == quote.non_value_add_cost_snapshot
    assert [(t.quantity, t.markup_percent) for t in restored.quantity_tiers] == [
        (t.quantity, t.markup_percent) for t in quote.quantity_tiers
    ]


def test_quote_from_dict_falls_back_to_default_tiers_when_missing():
    restored = Quote.from_dict({"customer": "Acme Co"})
    assert [(tier.quantity, tier.markup_percent) for tier in restored.quantity_tiers] == list(
        QUANTITY_PRESETS["Standard"]
    )


def test_legacy_quote_without_cost_split_keeps_previous_markup_behavior():
    quote = Quote.from_dict({"part_cost_snapshot": 23.50})

    assert quote.pricing_value_add_cost == 23.50
    assert quote.pricing_non_value_add_cost == 0.0
    assert quote.quantity_tiers[0].price_each(
        quote.pricing_value_add_cost, quote.pricing_non_value_add_cost
    ) == 70.50


def test_quote_save_and_load_round_trip(tmp_path):
    quote = Quote(
        customer="Acme Co",
        part_number="ABC-123",
        part_cost_snapshot=23.50,
        quantity_tiers=[QuantityTier(quantity=10, markup_percent=15)],
    )
    path = tmp_path / "quote.json"

    quote.save(path)
    loaded = Quote.load(path)

    assert loaded.customer == "Acme Co"
    assert loaded.part_number == "ABC-123"
    assert loaded.part_cost_snapshot == pytest.approx(23.50)
    assert loaded.quantity_tiers[0].quantity == 10
    assert loaded.quantity_tiers[0].markup_percent == 15


def test_quote_store_links_part_build_and_preserves_pricing_snapshot(selected_database):
    part_build = PartBuild(part_number="ABC-123", revision="A")
    PartBuildStore.save(part_build)
    quote = Quote(
        quote_number="Q-1001",
        customer="Acme Co",
        part_number=part_build.part_number,
        revision=part_build.revision,
        part_build_id=part_build.entity_id,
        part_cost_snapshot=23.5,
        value_add_cost_snapshot=2.7,
        non_value_add_cost_snapshot=20.8,
        quantity_tiers=[
            QuantityTier(quantity=1, markup_percent=15),
            QuantityTier(quantity=100, markup_percent=10),
        ],
    )

    QuoteStore.save(quote)
    restored = QuoteStore.load(quote.entity_id)

    assert restored is not None
    assert restored.entity_id == quote.entity_id
    assert restored.part_build_id == part_build.entity_id
    assert restored.part_cost_snapshot == pytest.approx(23.5)
    assert restored.value_add_cost_snapshot == pytest.approx(2.7)
    assert restored.non_value_add_cost_snapshot == pytest.approx(20.8)
    assert [(tier.quantity, tier.markup_percent) for tier in restored.quantity_tiers] == [
        (1, 15),
        (100, 10),
    ]


def test_quote_store_preserves_service_operations(selected_database):
    part_build = PartBuild(part_number="ABC-123", revision="A")
    PartBuildStore.save(part_build)
    quote = Quote(
        quote_number="Q-1002",
        customer="Acme Co",
        part_number=part_build.part_number,
        revision=part_build.revision,
        part_build_id=part_build.entity_id,
        service_operations=[
            ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=200, min_cost=1, markup=1.2),
            ServiceOperationSnapshot(op_type="Finish - Black Ox", min_charge=250, min_cost=2, markup=1.2),
        ],
    )

    QuoteStore.save(quote)
    restored = QuoteStore.load(quote.entity_id)

    assert restored is not None
    assert [
        (service.op_type, service.min_charge, service.min_cost, service.markup)
        for service in restored.service_operations
    ] == [
        ("Finish - Black Ox", 200.0, 1.0, 1.2),
        ("Finish - Black Ox", 250.0, 2.0, 1.2),
    ]


def test_quote_store_preserves_line_items(selected_database):
    part_build = PartBuild(part_number="SMT520760", revision="A")
    PartBuildStore.save(part_build)
    quote = Quote(
        quote_number="Q-1003",
        customer="Sampleton Advanced Material Technologies",
        part_number=part_build.part_number,
        revision=part_build.revision,
        part_build_id=part_build.entity_id,
        value_add_cost_snapshot=2.0,
        non_value_add_cost_snapshot=0.0,
        quantity_tiers=[QuantityTier(quantity=1, markup_percent=200), QuantityTier(quantity=5, markup_percent=90)],
    )
    quote.add_line_item(4)
    quote.add_line_item(8)

    QuoteStore.save(quote)
    restored = QuoteStore.load(quote.entity_id)

    assert restored is not None
    assert [item.quantity for item in restored.line_items] == [4, 8]
    assert restored.line_items[0].part_number == "SMT520760"
    assert restored.line_items[0].price_each == pytest.approx(quote.line_items[0].price_each)
    assert restored.line_items[1].extended_price == pytest.approx(quote.line_items[1].extended_price)


def test_quote_store_rejects_a_missing_part_build_reference(selected_database):
    quote = Quote(quote_number="Q-INVALID", part_build_id="missing-part")
    with pytest.raises(RuntimeError, match="Could not save quote"):
        QuoteStore.save(quote)


def test_find_line_item_matches_customer_part_revision_and_quantity(selected_database):
    quote = Quote(
        quote_number="Q-2001",
        customer="Sampleton Advanced Material Technologies",
        part_number="SMT520760",
        revision="A",
        value_add_cost_snapshot=2.0,
        quantity_tiers=[QuantityTier(quantity=4, markup_percent=200), QuantityTier(quantity=8, markup_percent=100)],
    )
    quote.add_line_item(4)
    quote.add_line_item(8)
    QuoteStore.save(quote)

    match = QuoteStore.find_line_item("sampleton advanced material technologies", "smt520760", "a", 8)

    assert match is not None
    assert match["quote_number"] == "Q-2001"
    assert match["price_each"] == pytest.approx(quote.line_items[1].price_each)
    assert match["extended_price"] == pytest.approx(quote.line_items[1].extended_price)


def test_find_line_item_returns_none_when_quantity_does_not_match(selected_database):
    quote = Quote(quote_number="Q-2002", customer="Acme Co", part_number="SMT520760", revision="A")
    quote.add_line_item(4)
    QuoteStore.save(quote)

    assert QuoteStore.find_line_item("Acme Co", "SMT520760", "A", 8) is None


def test_find_line_item_prefers_the_most_recently_saved_quote(selected_database):
    older = Quote(quote_number="Q-OLD", customer="Acme Co", part_number="SMT520760", revision="A")
    older.add_line_item(4)
    QuoteStore.save(older)

    newer = Quote(
        quote_number="Q-NEW",
        customer="Acme Co",
        part_number="SMT520760",
        revision="A",
        value_add_cost_snapshot=99.0,
    )
    newer.add_line_item(4)
    QuoteStore.save(newer)

    match = QuoteStore.find_line_item("Acme Co", "SMT520760", "A", 4)

    assert match is not None
    assert match["quote_number"] == "Q-NEW"



def test_quote_store_migrates_legacy_quote_cost_snapshot_columns(selected_database):
    quote_id = "legacy-quote"
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        connection.execute(
            """
            INSERT INTO quotes (
                id, quote_number, part_cost_snapshot, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (quote_id, "Q-OLD", 23.5, "2026-01-01", "2026-01-01"),
        )
        connection.execute("ALTER TABLE quotes DROP COLUMN value_add_cost_snapshot")
        connection.execute("ALTER TABLE quotes DROP COLUMN non_value_add_cost_snapshot")

    restored = QuoteStore.load(quote_id)

    assert restored is not None
    assert restored.part_cost_snapshot == pytest.approx(23.5)
    assert restored.value_add_cost_snapshot is None
    assert restored.pricing_value_add_cost == pytest.approx(23.5)
    assert restored.pricing_non_value_add_cost == 0.0


def test_quantity_tier_price_each_honors_a_custom_rounding_increment():
    tier = QuantityTier(quantity=10, markup_percent=15)
    # 23.50 * 1.15 = 27.025 -> rounds up to the next $1.00, not the default $0.50.
    assert tier.price_each(23.50, rounding_increment=1.00) == 28.00
    # A finer $0.01 increment should round up to the cent instead of masking it.
    assert tier.price_each(23.50, rounding_increment=0.01) == pytest.approx(27.03)


def test_quantity_tier_price_each_rejects_a_non_positive_rounding_increment():
    tier = QuantityTier(quantity=10, markup_percent=15)
    with pytest.raises(ValueError, match="rounding_increment"):
        tier.price_each(23.50, rounding_increment=0)


def test_quote_price_line_item_honors_a_custom_rounding_increment():
    quote = Quote(
        value_add_cost_snapshot=23.50,
        non_value_add_cost_snapshot=0.0,
        quantity_tiers=[QuantityTier(quantity=10, markup_percent=15)],
    )
    _markup_percent, price_each, extended_price = quote.price_line_item(10, rounding_increment=1.00)
    assert price_each == 28.00
    assert extended_price == pytest.approx(280.00)


def test_quote_price_line_item_rounds_unit_price_to_cents_before_extending():
    quote = Quote(
        value_add_cost_snapshot=23.50,
        non_value_add_cost_snapshot=0.0,
        quantity_tiers=[QuantityTier(quantity=10, markup_percent=15)],
    )

    _markup_percent, price_each, extended_price = quote.price_line_item(10, rounding_increment=0.001)

    assert price_each == pytest.approx(27.03)
    assert extended_price == pytest.approx(270.30)


def test_quote_settings_store_round_trips_the_rounding_increment(selected_database):
    from quote_builder.persistence import QuoteSettingsStore

    assert QuoteSettingsStore.get_rounding_increment() == pytest.approx(0.50)

    QuoteSettingsStore.save_rounding_increment(0.25)
    assert QuoteSettingsStore.get_rounding_increment() == pytest.approx(0.25)

    # Saving again should update the single settings row, not insert a second one.
    QuoteSettingsStore.save_rounding_increment(1.00)
    assert QuoteSettingsStore.get_rounding_increment() == pytest.approx(1.00)


def test_quote_settings_store_rejects_a_non_positive_rounding_increment(selected_database):
    from quote_builder.persistence import QuoteSettingsStore

    with pytest.raises(ValueError, match="rounding_increment"):
        QuoteSettingsStore.save_rounding_increment(0)

    with pytest.raises(ValueError, match="rounding_increment"):
        QuoteSettingsStore.save_rounding_increment(0.001)


def test_stage_part_build_snapshots_costs_and_service_operations(selected_database):
    from part_builder.operation_rates import OperationRates
    from part_builder.part_model import OperationLine

    rates = OperationRates()
    part_build = PartBuild(
        part_number="SMT520310",
        revision="A",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=30)],
    )
    quote = Quote()

    quote.stage_part_build(part_build, rates)

    assert (quote.part_number, quote.revision, quote.part_build_id) == ("SMT520310", "A", part_build.entity_id)
    assert quote.value_add_cost_snapshot == pytest.approx(part_build.value_add_cost(rates))
    assert quote.non_value_add_cost_snapshot == pytest.approx(part_build.non_value_add_cost(rates))
    assert quote.part_cost_snapshot == pytest.approx(
        quote.value_add_cost_snapshot + quote.non_value_add_cost_snapshot
    )
    assert quote.service_operations == []


@pytest.fixture
def assembly_costs(selected_database):
    from part_builder.operation_rates import OperationRate, OperationRates
    from part_builder.part_model import ExpenseLine, OperationLine

    rates = OperationRates()
    rates.save(60, [
        OperationRate("Mill", 1),
        OperationRate("Purchase Component", 0, value_add=False, markup=1.5),
        OperationRate("Finish", 0, value_add=False, is_service=True, min_charge=100, min_cost=1, markup=1.2),
    ])
    cap = PartBuild(part_number="CAP-100", revision="0", operation_lines=[
        OperationLine(op_type="Mill", total_minutes=20), OperationLine(op_type="Finish"),
    ], expense_lines=[ExpenseLine(name="Seal", package_quantity=10, assembly_quantity=1, cost_per_package=20)])
    PartBuildStore.save(cap)
    assembly = PartBuild(part_number="UNIT-100", revision="0",
                         operation_lines=[OperationLine(op_type="Mill", total_minutes=5)],
                         expense_lines=[ExpenseLine(name="Packaging", cost=1.25)])
    # Two distinct BOM rows deliberately reuse one saved component: one production quantity.
    for _ in range(2):
        step = OperationLine(op_type="Sub Component")
        assembly.operation_lines.append(step)
        assembly.expense_lines.append(ExpenseLine(
            name="Cap", linked_operation_id=step.entity_id, component_build_id=cap.entity_id,
        ))
    PartBuildStore.save(assembly)
    return assembly, cap, rates


def test_assembly_prices_component_quantities_and_services_without_double_markup(assembly_costs):
    assembly, cap, rates = assembly_costs
    quote = Quote()
    quote.stage_part_build(assembly, rates)
    tier = QuantityTier(20, 75)
    assert quote.pricing_value_add_cost == 45
    assert quote.pricing_non_value_add_cost == 7.25
    assert [(cost.part_number, cost.quantity_per_assembly) for cost in quote.assembly_costs] == [
        ("UNIT-100", 1), ("CAP-100", 2),
    ]
    assert quote.price_tier(tier) == 86
    assert quote.price_tier(tier, policy="assembly_quantity") == 92
    assert quote.price_line_item(20) == (75, 86, 1720)
    # At higher quantity the per-component service floor replaces the job minimum.
    assert quote.price_line_item(100)[1] == 73
    assert quote.add_line_item(20).part_number == assembly.part_number
    assert len(quote.line_items) == 1


def test_assembly_tier_cost_uses_each_policys_service_basis(assembly_costs):
    assembly, cap, rates = assembly_costs
    quote = Quote()
    quote.stage_part_build(assembly, rates)
    tier = QuantityTier(20, 75)
    # Unit: $5 labor + $1.25 packaging. Each of two caps: $20 labor + $3 seal + $100 / 40 finish minimum.
    assert quote.tier_cost(tier) == Decimal("57.25")
    assert quote.tier_cost(tier, policy="assembly_quantity") == Decimal("57.25")
    # Commodity prices components without the job minimum, so their cost uses the $1 floor instead.
    assert quote.tier_cost(tier, policy="commodity") == Decimal("54.25")


def test_assembly_quote_snapshots_survive_updates_and_replacing_staged_part(assembly_costs):
    assembly, cap, rates = assembly_costs
    quote = Quote(quote_number="SAMPLE-100")
    quote.stage_part_build(assembly, rates)
    line = quote.add_line_item(20)
    frozen = line.assembly_pricing_snapshot
    QuoteStore.save(quote)
    assert Quote.from_dict(quote.to_dict()) == quote
    assert QuoteStore.load(quote.entity_id) == quote
    cap.operation_lines[0].total_minutes = 30
    PartBuildStore.save(cap)
    restored = QuoteStore.load(quote.entity_id)
    assert restored.price_line_item(20)[1] == 86
    assert restored.line_items[0].price_each == 86
    quote.stage_part_build(assembly, rates)
    assert quote.price_line_item(20)[1] == 118
    assert line.assembly_pricing_snapshot == frozen
    assert frozen["builds"][1]["revision"] == "0"
    assert frozen["builds"][1]["value_add_cost"] == 20
    assert frozen["policy"] == "component_quantities"
    quote.stage_part_build(cap, rates)
    QuoteStore.save(quote)
    assert QuoteStore.load(quote.entity_id).line_items[0].assembly_pricing_snapshot == frozen
    from part_builder.reference_checks import database_references
    with open_connection() as connection:
        assert any("quote_line_items" in ref for ref in database_references(connection, cap))


def test_parent_policy_governs_nested_assembly_and_only_final_price_is_rounded(assembly_costs):
    from part_builder.part_model import ExpenseLine, OperationLine
    assembly, cap, rates = assembly_costs
    assembly.assembly_pricing_policy = "assembly_quantity"
    PartBuildStore.save(assembly)
    step = OperationLine(op_type="Sub Component")
    outer = PartBuild(part_number="KIT-100", operation_lines=[step], expense_lines=[
        ExpenseLine(name="Unit", linked_operation_id=step.entity_id, component_build_id=assembly.entity_id,
                    component_quantity=2),
    ])
    quote = Quote()
    quote.stage_part_build(outer, rates)
    breakdown = quote.assembly_breakdown(QuantityTier(10, 75))
    assert [(cost.part_number, qty, markup) for cost, qty, markup, _ in breakdown] == [
        ("KIT-100", 10, 75), ("UNIT-100", 20, 75), ("CAP-100", 40, 60),
    ]
    assert quote.price_line_item(10)[1] == 172
    # A fractional contribution must not be rounded once per component.
    for cost in quote.assembly_costs:
        cost.value_add_cost = 0
        cost.other_cost = 0.01
        cost.service_operations = []
    assert quote.price_line_item(10)[1] == 0.50


def test_failed_component_resolution_does_not_replace_staged_quote(assembly_costs):
    assembly, cap, rates = assembly_costs
    quote = Quote()
    quote.stage_part_build(cap, rates)
    before = quote.to_dict()
    assembly.expense_lines[1].component_build_id = "missing"
    with pytest.raises(ValueError, match="no longer exists"):
        quote.stage_part_build(assembly, rates)
    assert quote.to_dict() == before


def test_commodity_marks_up_only_assembly_labor_and_uses_all_service_floors(assembly_costs):
    from part_builder.part_model import OperationLine

    assembly, cap, rates = assembly_costs
    assembly.assembly_pricing_policy = "commodity"
    assembly.operation_lines.append(OperationLine(op_type="Finish"))
    PartBuildStore.save(assembly)
    assert PartBuildStore.load(assembly.entity_id).assembly_pricing_policy == "commodity"
    quote = Quote()
    quote.stage_part_build(assembly, rates)
    before = quote.to_dict()
    # Two caps contribute 2 * (20 labor + 3 purchased charge + 1 * 1.2 service).
    # Assembly adds its marked-up $5 labor, $1.25 flat charge and $1 * 1.2 service.
    for quantity, expected in ((1, 65.85), (20, 59.60), (100, 57.85)):
        assert quote.price_line_item(quantity, rounding_increment=0.01)[1] == expected
        rows = quote.assembly_breakdown(QuantityTier(quantity, quote.markup_percent_for_quantity(quantity)))
        assert rows[1][2] == 0
        assert float(rows[1][3]) == pytest.approx(48.4)
    assert quote.to_dict() == before
    line = quote.add_line_item(20)
    assert line.price_each == 60
    assert line.assembly_pricing_snapshot["policy"] == "commodity"
    assert line.assembly_pricing_snapshot["builds"][0]["service_operations"][0]["min_charge"] == 100
    QuoteStore.save(quote)
    assert QuoteStore.load(quote.entity_id) == quote
    assert Quote.from_dict(quote.to_dict()) == quote

    shop_rate, operations = rates.load()
    finish = next(op for op in operations if op.name == "Finish")
    finish.min_charge = 10000
    rates.save(shop_rate, operations)
    quote.stage_part_build(assembly, rates)
    assert quote.price_line_item(20)[1] == 60
    finish.min_cost = 2
    rates.save(shop_rate, operations)
    quote.stage_part_build(assembly, rates)
    assert quote.price_line_item(20)[1] == 63.5
    assert QuoteStore.load(quote.entity_id).line_items[0].price_each == 60


def test_commodity_keeps_nested_assembly_labor_at_cost(assembly_costs):
    from part_builder.part_model import ExpenseLine, OperationLine

    assembly, cap, rates = assembly_costs
    step = OperationLine(op_type="Sub Component")
    outer = PartBuild(part_number="KIT-100", assembly_pricing_policy="commodity", operation_lines=[
        step, OperationLine(op_type="Mill", total_minutes=10),
    ], expense_lines=[
        ExpenseLine(name="Units", linked_operation_id=step.entity_id,
                    component_build_id=assembly.entity_id, component_quantity=2),
    ])
    quote = Quote()
    quote.stage_part_build(outer, rates)
    rows = quote.assembly_breakdown(QuantityTier(10, 75))
    assert [(cost.part_number, qty, markup) for cost, qty, markup, _ in rows] == [
        ("KIT-100", 10, 75), ("UNIT-100", 20, 0), ("CAP-100", 40, 0),
    ]
    assert quote.price_line_item(10)[1] == 127
