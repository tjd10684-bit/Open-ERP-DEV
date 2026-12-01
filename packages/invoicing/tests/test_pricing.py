import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file
from part_builder.operation_rates import OperationRates
from part_builder.part_model import OperationLine, PartBuild
from part_builder.persistence import PartBuildStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import QUANTITY_PRESETS, QuantityTier, Quote

from invoicing.pricing import QUOTE_TIERS_PRESET, find_pricing_basis


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


def _saved_quote(part_build: PartBuild, quote_number: str = "SMT261005-01") -> Quote:
    quote = Quote(
        quote_number=quote_number,
        customer="SAMPLETON",
        part_number=part_build.part_number,
        revision=part_build.revision,
        part_build_id=part_build.entity_id,
        value_add_cost_snapshot=20.0,
        non_value_add_cost_snapshot=5.0,
        quantity_tiers=[QuantityTier(quantity=1, markup_percent=200), QuantityTier(quantity=10, markup_percent=100)],
    )
    QuoteStore.save(quote)
    return quote


def test_pricing_basis_prefers_the_latest_quote_cost_snapshot(selected_database):
    part_build = PartBuild(part_number="SMT520310", revision="A", customer="SAMPLETON")
    PartBuildStore.save(part_build)
    _saved_quote(part_build)

    basis = find_pricing_basis("sampleton", "smt520310", "a")

    assert basis is not None
    assert basis.source == "Quote SMT261005-01 cost snapshot"
    assert basis.preset_names[0] == QUOTE_TIERS_PRESET
    assert basis.default_preset == QUOTE_TIERS_PRESET
    # Quote tiers step down to the quantity-10 tier for qty 15: 20 * 2.0 + 5 = 45.00.
    assert basis.preset_markup(QUOTE_TIERS_PRESET, 15) == 100
    assert basis.price_each(15, 100) == pytest.approx(45.0)


def test_pricing_basis_markup_override_and_rounding(selected_database):
    part_build = PartBuild(part_number="SMT520310", revision="A")
    PartBuildStore.save(part_build)
    _saved_quote(part_build)

    basis = find_pricing_basis("SAMPLETON", "SMT520310", "A")

    assert basis is not None
    # 20 * 1.33 + 5 = 31.60 -> rounds up to the next $0.50 by default, or $1.00 when configured.
    assert basis.price_each(15, 33) == pytest.approx(32.0)
    assert basis.price_each(15, 33, rounding_increment=1.0) == pytest.approx(32.0)
    assert basis.price_each(15, 30, rounding_increment=0.25) == pytest.approx(31.0)


def test_named_presets_use_the_quote_builder_step_function(selected_database):
    part_build = PartBuild(part_number="SMT520310", revision="A")
    PartBuildStore.save(part_build)
    _saved_quote(part_build)

    basis = find_pricing_basis("SAMPLETON", "SMT520310", "A")

    assert basis is not None
    standard = dict(QUANTITY_PRESETS["Standard"])
    assert basis.preset_markup("Standard", 15) == standard[10]
    assert basis.preset_markup("Standard", 1000) == standard[100]
    with pytest.raises(ValueError):
        basis.preset_markup("Nope", 15)


@pytest.mark.parametrize("policy,standard_price,low_price", [
    ("component_quantities", 64, 58), ("commodity", 40, 40),
])
def test_assembly_nonquoted_quantity_uses_component_tiers_and_selected_preset(
    selected_database, policy, standard_price, low_price,
):
    from part_builder.part_model import ExpenseLine

    cap = PartBuild(part_number="CAP-100", operation_lines=[OperationLine(op_type="Mill", line_charge=20)])
    PartBuildStore.save(cap)
    step = OperationLine(op_type="Sub Component")
    assembly = PartBuild(part_number="UNIT-100", assembly_pricing_policy=policy, operation_lines=[step], expense_lines=[
        ExpenseLine(name="Caps", linked_operation_id=step.entity_id,
                    component_build_id=cap.entity_id, component_quantity=2),
    ])
    PartBuildStore.save(assembly)
    basis = find_pricing_basis("", "UNIT-100", "")
    assert basis.price_each(20, 75) == standard_price
    assert basis.price_each(20, 60, preset_name="Low") == low_price
    assert basis.quote.quantity_tiers[0].markup_percent == 200
    quote = basis.quote
    quote.add_line_item(20)
    QuoteStore.save(quote)
    cap.operation_lines[0].line_charge = 99
    PartBuildStore.save(cap)
    assert find_pricing_basis("", "UNIT-100", "").price_each(20, 75) == standard_price


def test_pricing_basis_falls_back_to_the_part_build_when_never_quoted(selected_database):
    other_customer = PartBuild(part_number="WALKIN-1", revision="B", customer="Someone Else")
    PartBuildStore.save(other_customer)
    part_build = PartBuild(
        part_number="WALKIN-1",
        revision="B",
        customer="Walk-In Co",
        operation_lines=[OperationLine(op_type="Mill", total_minutes=30)],
    )
    PartBuildStore.save(part_build)

    basis = find_pricing_basis("walk-in co", "walkin-1", "b")

    assert basis is not None
    assert basis.source == "Part Build WALKIN-1 Rev B (current costs)"
    assert basis.quote.part_build_id == part_build.entity_id
    assert basis.has_quote_tiers is False
    assert basis.default_preset == "Standard"
    assert QUOTE_TIERS_PRESET not in basis.preset_names
    assert basis.quote.pricing_value_add_cost == pytest.approx(part_build.value_add_cost(OperationRates()))


def test_pricing_basis_is_none_without_a_quote_or_part_build(selected_database):
    assert find_pricing_basis("SAMPLETON", "UNKNOWN", "A") is None
