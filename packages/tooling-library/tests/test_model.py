import pytest

from tooling_library.gui import parse_length
from tooling_library.model import (
    Component, SupplierPrice, ToolAssembly, ToolItem, assembly_from_dict, assembly_to_dict,
)


def _cutter(**changes):
    values = dict(description='1/4" 3FL', manufacturer="Harvey", manufacturer_part="360014X", diameter_in=0.25,
                  shank_in=0.25, flute_length_in=0.75, overall_length_in=2.5)
    values.update(changes)
    return ToolItem(**values)


def test_preferred_supplier_falls_back_to_cheapest_then_first():
    item = _cutter(suppliers=[SupplierPrice(supplier="A"), SupplierPrice(supplier="B", price=20),
                              SupplierPrice(supplier="C", price=15)])
    assert item.preferred_supplier().supplier == "C"
    item.suppliers[1].is_preferred = True
    assert item.preferred_supplier().supplier == "B"
    assert _cutter(suppliers=[SupplierPrice(supplier="A")]).preferred_supplier().supplier == "A"
    assert _cutter().preferred_supplier() is None


def test_unit_price_divides_pack_price():
    item = _cutter(item_type="Insert", pack_qty=10, suppliers=[SupplierPrice(supplier="A", price=85)])
    assert item.unit_price() == 8.5
    assert _cutter().problems() == ["needs supplier", "needs supplier part #", "no price"]
    assert ToolItem().problems() == ["needs supplier", "needs supplier part #", "needs description", "no price"]
    assert ToolItem(description="Generic insert", suppliers=[
        SupplierPrice(supplier="A", supplier_part="ABC", price=85),
        SupplierPrice(supplier="B", supplier_part="XYZ", price=90),
    ]).problems() == []


def test_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        ToolItem(pack_qty=0)
    with pytest.raises(ValueError):
        ToolItem(diameter_in=-1)
    with pytest.raises(ValueError):
        SupplierPrice(price=-1)
    with pytest.raises(ValueError):
        Component(item_id="x", quantity=0)
    with pytest.raises(ValueError):
        ToolAssembly(stick_out_override_in=-0.1)


def test_assembly_stick_out_override_cost_and_checks():
    cutter = _cutter(suppliers=[SupplierPrice(supplier="A", price=30)])
    holder = ToolItem(item_type="Holder", description="ER16 X 60mm", collet_system="ER16",
                      suppliers=[SupplierPrice(supplier="A", price=100)])
    collet = ToolItem(item_type="Collet", description="ER16 1/4", collet_system="ER16", diameter_in=0.25)
    items = {item.entity_id: item for item in (cutter, holder, collet)}
    assembly = ToolAssembly(name="1/4 3FL", tool_number=3, stick_out_in=1.0, components=[
        Component(item_id=cutter.entity_id), Component(item_id=holder.entity_id, role="Holder")])
    assert assembly.label() == "T3 1/4 3FL"
    assert assembly.stick_out() == 1.0 and assembly.stick_out_source() == "Fusion"
    assert assembly.cost(items) == (130.0, True)
    assert assembly.problems(items) == ["needs a collet (ER16)"]
    assembly.components.append(Component(item_id=collet.entity_id, role="Collet"))
    assert assembly.cost(items) == (130.0, False)
    assert assembly.problems(items) == []
    assembly.stick_out_override_in = 0.5
    assert assembly.stick_out() == 0.5 and assembly.stick_out_source() == "override"
    assert any("flute length" in problem for problem in assembly.problems(items))
    assembly.stick_out_override_in = 3.0
    assert any("OAL" in problem for problem in assembly.problems(items))
    collet.diameter_in = 0.375
    assert any("collet" in problem for problem in assembly.problems(items))


def test_assembly_problems_flag_missing_parts():
    holder = ToolItem(item_type="Holder", description="Holder")
    items = {holder.entity_id: holder}
    assembly = ToolAssembly(name="x", fusion_missing=True, components=[Component(item_id="gone")])
    problems = assembly.problems(items)
    assert "no longer in the Fusion library" in problems
    assert "a component is no longer in the catalog" in problems
    assert "no cutter" in problems


def test_assembly_dict_round_trip():
    assembly = ToolAssembly(name="A", tool_number=4, components=[Component(item_id="item-1", notes="x")])
    assert assembly_from_dict(assembly_to_dict(assembly)) == assembly


@pytest.mark.parametrize(("text", "expected"), [
    ("1/4", 0.25), ("1-1/2", 1.5), ('.375"', 0.375), ("0.5 in", 0.5), ("6mm", round(6 / 25.4, 5)), ("", None),
])
def test_parse_length(text, expected):
    assert parse_length(text, "Length") == pytest.approx(expected) if expected is not None else parse_length(
        text, "Length") is None


@pytest.mark.parametrize("text", ["abc", "-1", "1/0"])
def test_parse_length_rejects_bad_text(text):
    with pytest.raises(ValueError):
        parse_length(text, "Length")


def test_supplier_line_pack_qty_sets_unit_price_and_cheapest_choice():
    single = SupplierPrice(supplier="McMaster-Carr", supplier_part="8870A27", price=3.29)
    dozen = SupplierPrice(supplier="McMaster-Carr", supplier_part="8870A127", price=37.20, pack_qty=12)
    item = _cutter(item_type="Drill", suppliers=[single, dozen])
    assert item.preferred_supplier() is dozen
    assert item.unit_price() == 3.1
    single.is_preferred = True
    assert item.unit_price() == 3.29
    assert item.line_pack_qty(dozen) == 12 and item.line_pack_qty(single) == 1
    with pytest.raises(ValueError):
        SupplierPrice(pack_qty=0)
