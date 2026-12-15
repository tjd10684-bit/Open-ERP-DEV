"""Tests for the Part Builder part-build calculation model and operation-rates store."""

from __future__ import annotations

from pathlib import Path

import pytest

from qms_common import database as suite_database
from qms_common.database import create_database_file, open_connection
from part_builder.operation_rates import OperationRate, OperationRates
from part_builder.part_model import ExpenseLine, OperationLine, PartBuild
from part_builder.persistence import PartBuildStore, ensure_schema


@pytest.fixture
def selected_database(tmp_path, monkeypatch):
    path = create_database_file(tmp_path / "open_erp.sqlite3")
    monkeypatch.setattr(suite_database, "_database_path", path)
    return path


class _StubRates:
    """Minimal stand-in for OperationRates: shop_rate x ratio, keyed by op_type name."""

    def __init__(self, shop_rate: float, ratios: dict[str, float]) -> None:
        self._shop_rate = shop_rate
        self._ratios = ratios

    def cost_per_min(self, name: str) -> float:
        ratio = self._ratios.get(name)
        if ratio is None:
            return 0.0
        return (self._shop_rate * ratio) / 60.0

    def get_rate(self, name: str) -> OperationRate | None:
        ratio = self._ratios.get(name)
        if ratio is None:
            return None
        return OperationRate(name=name, shop_rate_ratio=ratio, value_add=True)


def test_operation_line_op_total_combines_time_cost_and_line_charge():
    rates = _StubRates(shop_rate=120.0, ratios={"Mill": 1.0})  # 120 * 1.0 / 60 = 2.0 $/min
    line = OperationLine(op_type="Mill", total_minutes=10, line_charge=5.0)

    assert line.cost_per_min(rates) == pytest.approx(2.0)
    assert line.op_total(rates) == pytest.approx(25.0)  # 10 * 2.0 + 5.0


def _link_component(assembly, component, quantity=1):
    step = OperationLine(op_type="Sub Component")
    expense = ExpenseLine(
        name="Sub Component", linked_operation_id=step.entity_id,
        component_build_id=component.entity_id, component_quantity=quantity,
    )
    assembly.operation_lines.append(step)
    assembly.expense_lines.append(expense)
    return expense


def test_sub_components_use_current_costs_and_keep_value_add_separate(selected_database):
    rates = _StubRates(60, {"Mill": 1})
    child = PartBuild(part_number="CAP-100", revision="0",
                      operation_lines=[OperationLine(op_type="Mill", total_minutes=20)],
                      expense_lines=[ExpenseLine(name="Material", cost=3)])
    PartBuildStore.save(child)
    assembly = PartBuild(part_number="ASSEMBLY-100",
                         operation_lines=[OperationLine(op_type="Mill", total_minutes=5)])
    expense = _link_component(assembly, child, 2)
    assembly.sync_non_value_add_expenses(rates)
    PartBuildStore.save(assembly)
    restored = PartBuildStore.load(assembly.entity_id)
    assert restored == assembly
    assert PartBuild.from_dict(assembly.to_dict()) == assembly
    assert restored.value_add_cost(rates) == 45
    assert restored.non_value_add_cost(rates) == 6
    assert restored.part_cost(rates) == 51
    assert expense.total_cost(rates) == 46
    child.operation_lines[0].total_minutes = 30
    PartBuildStore.save(child)
    assert restored.part_cost(rates) == 71
    original_step = expense.linked_operation_id
    PartBuildStore.save(restored, as_new=True)
    assert restored.expense_lines[0].component_build_id == child.entity_id
    assert restored.expense_lines[0].linked_operation_id != original_step
    assert restored.expense_lines[0].linked_operation_id == restored.operation_lines[1].entity_id


def test_nested_components_pool_repeated_parts_and_reject_cycles_atomically(selected_database):
    cap = PartBuild(part_number="CAP-100")
    PartBuildStore.save(cap)
    subassembly = PartBuild(part_number="MODULE-100")
    _link_component(subassembly, cap, 2)
    PartBuildStore.save(subassembly)
    assembly = PartBuild(part_number="UNIT-100")
    _link_component(assembly, subassembly, 3)
    _link_component(assembly, cap, 4)
    PartBuildStore.save(assembly)
    assert {build.part_number: qty for build, qty in assembly.component_requirements()} == {
        "UNIT-100": 1, "MODULE-100": 3, "CAP-100": 10,
    }
    before = PartBuildStore.load(cap.entity_id)
    _link_component(cap, assembly)
    with pytest.raises(ValueError, match="Circular"):
        PartBuildStore.save(cap)
    assert PartBuildStore.load(cap.entity_id) == before
    self_link = PartBuild(part_number="SELF-100")
    _link_component(self_link, self_link)
    with pytest.raises(ValueError, match="Circular"):
        PartBuildStore.save(self_link)
    assert PartBuildStore.load(self_link.entity_id) is None


@pytest.mark.parametrize("quantity", [0, -1, 1.5, float("nan"), float("inf"), True])
def test_invalid_component_quantity_cannot_be_saved(selected_database, quantity):
    child = PartBuild(part_number="CAP-100")
    PartBuildStore.save(child)
    assembly = PartBuild(part_number="UNIT-100")
    _link_component(assembly, child, quantity)
    with pytest.raises(ValueError, match="Quantity per assembly"):
        PartBuildStore.save(assembly)
    assert PartBuildStore.load(assembly.entity_id) is None


def test_sub_component_step_creates_placeholder_and_cannot_be_silently_priced(selected_database):
    rates = OperationRates()
    assert "Sub Component" in rates.get_step_names()
    assembly = PartBuild(operation_lines=[OperationLine(op_type="Sub Component", total_minutes=99, line_charge=99)])
    assembly.sync_non_value_add_expenses(rates)
    expense = assembly.expense_lines[0]
    assert expense.is_sub_component and expense.component_build_id == ""
    assert assembly.total_minutes() == 0
    with pytest.raises(ValueError, match="select a saved component"):
        assembly.part_cost(rates)
    with pytest.raises(ValueError, match="select a saved component"):
        PartBuildStore.save(assembly)
    expense.component_build_id = "no-longer-exists"
    with pytest.raises(ValueError, match="no longer exists"):
        assembly.part_cost(rates)
    assembly.operation_lines[0].op_type = "Purchase Component"
    assembly.sync_non_value_add_expenses(rates)
    assert not assembly.expense_lines[0].is_sub_component
    assert assembly.expense_lines[0].entity_id == expense.entity_id


def test_component_migration_and_reference_protection(selected_database):
    from part_builder.reference_checks import database_references
    child = PartBuild(part_number="CAP-100")
    PartBuildStore.save(child)
    with open_connection() as connection:
        connection.execute("ALTER TABLE part_build_expenses DROP COLUMN component_build_id")
        connection.execute("ALTER TABLE part_build_expenses DROP COLUMN component_quantity")
        connection.execute("ALTER TABLE part_builds DROP COLUMN assembly_pricing_policy")
    assert PartBuildStore.load(child.entity_id) == child
    assembly = PartBuild(part_number="UNIT-100")
    _link_component(assembly, child)
    PartBuildStore.save(assembly)
    with open_connection() as connection:
        assert any("Assembly: UNIT-100" in ref for ref in database_references(connection, child))


def test_operation_line_unknown_op_type_costs_nothing():
    rates = _StubRates(shop_rate=120.0, ratios={})
    line = OperationLine(op_type="Unknown Op", total_minutes=10, line_charge=5.0)

    assert line.cost_per_min(rates) == 0.0
    assert line.op_total(rates) == pytest.approx(5.0)


def test_note_only_step_preserves_description_without_minutes_or_cost():
    rates = _StubRates(shop_rate=120.0, ratios={"Mill": 1.0})
    line = OperationLine(
        description="Use zero point fixture plate WCS 1 through 4 rough, 5 through 8 finish",
        total_minutes=99,
    )

    assert line.step_kind == "note"
    assert line.cost_per_min(rates) == 0.0
    assert line.op_total(rates) == 0.0


def test_charge_only_step_contributes_charge_but_not_minutes():
    rates = _StubRates(shop_rate=120.0, ratios={"Mill": 1.0})
    line = OperationLine(description="Material cert", total_minutes=15, line_charge=0.5)
    part_build = PartBuild(operation_lines=[line])

    assert line.step_kind == "charge"
    assert line.op_total(rates) == pytest.approx(0.5)
    assert part_build.total_minutes() == 0
    assert part_build.total_labor_cost(rates) == pytest.approx(0.5)


def test_purchase_stock_step_has_no_time_or_line_cost():
    rates = _StubRates(shop_rate=120.0, ratios={"Purchase Stock": 1.0})
    line = OperationLine(
        op_type="Purchase Stock",
        total_minutes=30,
        line_charge=12.0,
        description="Buy raw stock",
    )
    part_build = PartBuild(operation_lines=[line])

    assert line.is_purchase_stock
    assert line.raw_op_total(rates) == 0.0
    assert line.op_total(rates) == 0.0
    assert part_build.total_minutes() == 0
    assert part_build.value_add_cost(rates) == 0.0
    assert part_build.non_value_add_operation_cost(rates) == 0.0


def test_purchase_stock_step_saves_without_a_manual_additional_expense(tmp_path: Path):
    """Purchase Stock now auto-generates its own linked expense (see
    ``test_purchase_stock_is_converted_to_linked_operation_expense``), so saving no longer
    requires the user to add one manually first."""
    part_build = PartBuild(
        operation_lines=[OperationLine(op_type="Purchase Stock", description="Buy raw stock")]
    )

    save_path = tmp_path / "purchase-stock-without-expense.json"
    part_build.save(save_path)
    assert save_path.exists()


def test_part_build_totals_across_multiple_operation_lines_and_expenses():
    rates = _StubRates(shop_rate=120.0, ratios={"Saw Cut": 0.5, "Mill": 1.0})
    part_build = PartBuild(
        operation_lines=[
            OperationLine(op_type="Saw Cut", total_minutes=5, line_charge=0.0),
            OperationLine(op_type="Mill", total_minutes=10, line_charge=2.5),
        ],
        expense_lines=[
            ExpenseLine(name="Material", cost=3.0),
            ExpenseLine(name="Packaging", cost=0.5),
        ],
    )

    assert part_build.total_minutes() == pytest.approx(15)
    # Saw Cut: 5 * (120*0.5/60) = 5 * 1.0 = 5.0; Mill: 10 * 2.0 + 2.5 = 22.5
    assert part_build.total_labor_cost(rates) == pytest.approx(27.5)
    assert part_build.total_expense_cost() == pytest.approx(3.5)
    assert part_build.part_cost(rates) == pytest.approx(31.0)


def test_part_build_separates_value_add_and_other_charges_for_quote_pricing(tmp_path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    part_build = PartBuild(
        operation_lines=[OperationLine(op_type="Hand Work", total_minutes=1.125)],
        expense_lines=[
            ExpenseLine(name="Purchased material", package_quantity=10, assembly_quantity=1, cost_per_package=60.4)
        ],
    )
    rates.save(
        120,
        [
            OperationRate(name="Hand Work", shop_rate_ratio=1.2, value_add=True),
            OperationRate(name="Purchase Component", shop_rate_ratio=0, markup=1.15, value_add=False),
        ],
    )

    assert part_build.value_add_cost(rates) == pytest.approx(2.7)
    assert part_build.non_value_add_cost(rates) == pytest.approx(6.946)
    assert part_build.part_cost(rates) == pytest.approx(9.646)


def test_non_value_add_operation_uses_service_markup(tmp_path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    rates.save(
        120,
        [OperationRate(name="Finish - Anodize", shop_rate_ratio=0, min_charge=25, markup=1.1, value_add=False)],
    )
    line = OperationLine(op_type="Finish - Anodize", line_charge=20)

    assert line.op_total(rates) == pytest.approx(22.0)


def test_non_value_add_operation_syncs_to_linked_expense_without_double_counting(tmp_path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    rates.save(
        120,
        [OperationRate(name="Finish - Anodize", shop_rate_ratio=0, markup=1.1, value_add=False)],
    )
    operation = OperationLine(op_type="Finish - Anodize", line_charge=20)
    part_build = PartBuild(
        operation_lines=[OperationLine(description="Mask threads"), operation],
        expense_lines=[ExpenseLine(name="Material", cost=5.0)],
    )

    part_build.sync_non_value_add_expenses(rates)

    assert len(part_build.expense_lines) == 2
    generated = part_build.expense_lines[1]
    assert generated.name == "Op2 - Finish - Anodize"
    assert generated.linked_operation_id == operation.entity_id
    assert generated.cost == pytest.approx(22.0)
    assert part_build.non_value_add_operation_cost(rates) == 0.0
    assert part_build.total_labor_cost(rates) == 0.0
    assert part_build.total_expense_cost(rates) == pytest.approx(27.0)

    # Once created, the linked expense's cost is the user's to define (e.g. via the Additional
    # Expenses calculators); later changes to the source operation's Line Charge must not
    # silently overwrite it.
    operation.line_charge = 30
    part_build.sync_non_value_add_expenses(rates)
    assert generated.cost == pytest.approx(22.0)
    assert generated.name == "Op2 - Finish - Anodize"

    # The user redefines the expense's cost directly (e.g. through a calculator mode); it must
    # survive further syncs too.
    generated.cost = 99.0
    part_build.sync_non_value_add_expenses(rates)
    assert generated.cost == pytest.approx(99.0)

    part_build.operation_lines.reverse()
    part_build.sync_non_value_add_expenses(rates)
    assert generated.name == "Op1 - Finish - Anodize"

    part_build.operation_lines.remove(operation)
    part_build.sync_non_value_add_expenses(rates)
    assert all(expense.linked_operation_id is None for expense in part_build.expense_lines)
    assert [expense.name for expense in part_build.expense_lines] == ["Material"]


def test_service_operation_has_no_time_or_line_cost(tmp_path):
    """A Service Op Type (e.g. an outside finish billed with a minimum charge) has no time or
    line charge in Part Builder - its cost is quantity-dependent and only known in Quote
    Builder; see ``is_service``."""
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    rates.save(
        120,
        [
            OperationRate(
                name="Finish - Black Ox",
                shop_rate_ratio=0,
                min_charge=200,
                min_cost=1,
                markup=1.2,
                value_add=False,
                is_service=True,
            )
        ],
    )
    line = OperationLine(op_type="Finish - Black Ox", total_minutes=30, line_charge=20)
    part_build = PartBuild(operation_lines=[line])

    assert line.is_service(rates)
    assert not line.is_value_add(rates)
    assert line.raw_op_total(rates) == 0.0
    assert line.op_total(rates) == 0.0
    assert part_build.value_add_cost(rates) == 0.0
    assert part_build.non_value_add_operation_cost(rates) == 0.0


def test_service_operation_auto_links_a_zero_cost_expense(tmp_path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    rates.save(
        120,
        [
            OperationRate(
                name="Finish - Black Ox",
                shop_rate_ratio=0,
                min_charge=200,
                min_cost=1,
                markup=1.2,
                value_add=False,
                is_service=True,
            )
        ],
    )
    operation = OperationLine(op_type="Finish - Black Ox")
    part_build = PartBuild(operation_lines=[operation])

    part_build.sync_non_value_add_expenses(rates)

    assert len(part_build.expense_lines) == 1
    generated = part_build.expense_lines[0]
    assert generated.name == "Op1 - Finish - Black Ox"
    assert generated.linked_operation_id == operation.entity_id
    assert generated.cost == pytest.approx(0.0)


def test_purchase_stock_is_converted_to_linked_operation_expense():
    """Purchase Stock is a non-value-add operation like any other: it auto-generates a linked
    Additional Expense so its cost is standardized and editable via the expense calculators."""
    part_build = PartBuild(
        operation_lines=[OperationLine(op_type="Purchase Stock")],
    )

    part_build.sync_non_value_add_expenses(_StubRates(shop_rate=120.0, ratios={}))

    assert len(part_build.expense_lines) == 1
    generated = part_build.expense_lines[0]
    assert generated.name == "Op1 - Purchase Stock"
    assert generated.linked_operation_id == part_build.operation_lines[0].entity_id
    assert generated.cost == pytest.approx(0.0)


def test_part_build_round_trips_through_dict():
    linked_operation = OperationLine(op_type="Finish - Anodize", line_charge=10)
    part_build = PartBuild(
        part_number="ABC-123",
        revision="B",
        description="Bracket",
        customer="Acme Co",
        operation_lines=[
            OperationLine(op_type="Mill", description="Rough mill", total_minutes=12, line_charge=1.5),
            linked_operation,
            OperationLine(description="Use 3D printed jaws to locate"),
        ],
        expense_lines=[
            ExpenseLine(name="Material", cost=4.25),
            ExpenseLine(
                name="Op2 - Finish - Anodize",
                cost=11.0,
                linked_operation_id=linked_operation.entity_id,
            ),
        ],
    )

    restored = PartBuild.from_dict(part_build.to_dict())

    assert restored.part_number == "ABC-123"
    assert restored.revision == "B"
    assert restored.description == "Bracket"
    assert restored.customer == "Acme Co"
    assert len(restored.operation_lines) == 3
    assert restored.operation_lines[0].op_type == "Mill"
    assert restored.operation_lines[0].total_minutes == pytest.approx(12)
    assert restored.operation_lines[2].description == "Use 3D printed jaws to locate"
    assert restored.operation_lines[2].step_kind == "note"
    assert len(restored.expense_lines) == 2
    assert restored.expense_lines[0].name == "Material"
    assert restored.expense_lines[0].cost == pytest.approx(4.25)
    assert restored.expense_lines[1].linked_operation_id == restored.operation_lines[1].entity_id


def test_part_build_save_and_load_round_trip(tmp_path: Path):
    part_build = PartBuild(part_number="SAVE-1")
    part_build.operation_lines.append(OperationLine(op_type="Turn", total_minutes=3, line_charge=0.0))
    part_build.expense_lines.append(ExpenseLine(name="Material", cost=1.5))

    save_path = tmp_path / "part_builds" / "save-1.json"
    part_build.save(save_path)
    assert save_path.exists()

    loaded = PartBuild.load(save_path)
    assert loaded.part_number == "SAVE-1"
    assert loaded.operation_lines[0].op_type == "Turn"
    assert loaded.expense_lines[0].cost == pytest.approx(1.5)


def test_part_build_store_preserves_ordered_build_steps_and_expenses(selected_database):
    part_build = PartBuild(
        part_number="ABC-123",
        revision="A",
        description="Bracket",
        operation_lines=[
            OperationLine(op_type="Saw Cut", description="Cut to length", total_minutes=2),
            OperationLine(description="Stock: MMC 9083K47, 6 ft"),
            OperationLine(description="Material cert", line_charge=0.5),
            OperationLine(op_type="Mill", description="Use zero point fixture", total_minutes=7),
        ],
        expense_lines=[ExpenseLine(name="Packaging", cost=1.25)],
    )

    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    assert restored.entity_id == part_build.entity_id
    assert [line.description for line in restored.operation_lines] == [
        "Cut to length",
        "Stock: MMC 9083K47, 6 ft",
        "Material cert",
        "Use zero point fixture",
    ]
    assert [line.step_kind for line in restored.operation_lines] == [
        "operation",
        "note",
        "charge",
        "operation",
    ]
    assert restored.expense_lines[0].name == "Packaging"


def test_part_build_store_can_update_and_save_as_a_distinct_record(selected_database):
    part_build = PartBuild(part_number="ABC-123", revision="A")
    PartBuildStore.save(part_build)
    part_build.description = "Updated"
    PartBuildStore.save(part_build)
    duplicate = PartBuildStore.load(part_build.entity_id)

    assert duplicate is not None
    assert duplicate.description == "Updated"
    original_id = part_build.entity_id
    new_id = PartBuildStore.save(part_build, as_new=True)
    assert new_id != original_id
    assert len(PartBuildStore.list_summaries()) == 2


def test_stale_part_build_save_is_rejected_without_overwriting_header_or_steps(selected_database):
    part_build = PartBuild(
        part_number="STALE-1",
        description="Original",
        operation_lines=[OperationLine(description="Original step")],
    )
    entity_id = PartBuildStore.save(part_build)
    first_editor = PartBuildStore.load(entity_id)
    stale_editor = PartBuildStore.load(entity_id)
    assert first_editor is not None
    assert stale_editor is not None

    first_editor.description = "Saved by first editor"
    first_editor.operation_lines[0].description = "First editor step"
    PartBuildStore.save(first_editor)
    stale_editor.revision = "B"
    stale_editor.operation_lines[0].description = "Stale editor step"

    from qms_common.database import StaleRecordError

    with pytest.raises(StaleRecordError, match="changed after you opened it"):
        PartBuildStore.save(stale_editor)

    saved = PartBuildStore.load(entity_id)
    assert saved is not None
    assert saved.description == "Saved by first editor"
    assert saved.revision == ""
    assert saved.operation_lines[0].description == "First editor step"


def test_part_build_store_preserves_customer(selected_database):
    part_build = PartBuild(part_number="ABC-123", revision="A", customer="Acme Co")

    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    assert restored.customer == "Acme Co"


def test_part_build_store_saves_purchase_stock_without_requiring_a_manual_expense(selected_database):
    """``PartBuildStore.save`` persists data as-is; the GUI calls
    ``sync_non_value_add_expenses`` before saving to auto-generate Purchase Stock's linked
    expense (see ``test_purchase_stock_is_converted_to_linked_operation_expense``)."""
    part_build = PartBuild(
        part_number="STOCK-1",
        operation_lines=[OperationLine(op_type="Purchase Stock")],
    )

    PartBuildStore.save(part_build)

    assert [row["part_number"] for row in PartBuildStore.list_summaries()] == ["STOCK-1"]


def test_part_build_store_list_summaries_includes_customer_and_sorts_by_it(selected_database):
    PartBuildStore.save(PartBuild(part_number="PART-A", customer="Zeta Corp"))
    PartBuildStore.save(PartBuild(part_number="PART-B", customer="Acme Co"))
    PartBuildStore.save(PartBuild(part_number="PART-C", customer=""))

    summaries = PartBuildStore.list_summaries()

    assert [row["customer"] for row in summaries] == ["", "Acme Co", "Zeta Corp"]
    assert all("customer" in row for row in summaries)


def test_part_build_store_migrates_existing_database_missing_customer_column(selected_database):
    from qms_common.database import open_connection

    # Simulate a database saved before the Customer column existed.
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        connection.execute("DROP INDEX IF EXISTS part_builds_customer_idx")
        connection.execute("ALTER TABLE part_builds DROP COLUMN customer")

    part_build = PartBuild(part_number="ABC-123", customer="Acme Co")
    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    assert restored.customer == "Acme Co"


def test_expense_line_total_cost_computes_purchased_component_cost():
    # Matches the original workbook's PURCHASE COMPONENT block: PKG=10, ASM=1, $60.40/pkg.
    expense = ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40)

    assert expense.is_purchased_component is True
    assert expense.total_cost() == pytest.approx(6.04)


def test_expense_line_rejects_negative_purchased_component_values():
    with pytest.raises(ValueError, match="Asm Qty"):
        ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=-1, cost_per_package=60.40)
    with pytest.raises(ValueError, match="Cost per Pkg"):
        ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=-60.40)


def test_linked_expense_survives_operation_edit_with_preserved_identity(tmp_path: Path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    rates.save(
        120,
        [OperationRate(name="Outsource - Heat Treat", shop_rate_ratio=0, markup=1.1, value_add=False)],
    )
    original_operation = OperationLine(op_type="Outsource - Heat Treat", line_charge=10)
    part_build = PartBuild(operation_lines=[original_operation])
    part_build.sync_non_value_add_expenses(rates)
    linked_expense = part_build.expense_lines[0]
    linked_expense.cost = 25.0

    part_build.operation_lines[0] = OperationLine(
        entity_id=original_operation.entity_id,
        op_type="Outsource - Heat Treat",
        description="Updated details",
        line_charge=12,
    )
    part_build.sync_non_value_add_expenses(rates)

    assert part_build.expense_lines[0].entity_id == linked_expense.entity_id
    assert part_build.expense_lines[0].cost == pytest.approx(25.0)


def test_expense_line_total_cost_falls_back_to_flat_cost_when_not_a_component():
    expense = ExpenseLine(name="Outside Heat Treat", cost=2.0)

    assert expense.is_purchased_component is False
    assert expense.total_cost() == pytest.approx(2.0)


def test_part_build_total_expense_cost_includes_purchased_components():
    part_build = PartBuild(
        expense_lines=[
            ExpenseLine(name="Material", cost=3.0),
            ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40),
        ]
    )

    assert part_build.total_expense_cost() == pytest.approx(9.04)


def test_expense_line_round_trips_purchased_component_through_dict():
    part_build = PartBuild(
        expense_lines=[
            ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40)
        ]
    )

    restored = PartBuild.from_dict(part_build.to_dict())

    assert len(restored.expense_lines) == 1
    restored_expense = restored.expense_lines[0]
    assert restored_expense.package_quantity == pytest.approx(10)
    assert restored_expense.assembly_quantity == pytest.approx(1)
    assert restored_expense.cost_per_package == pytest.approx(60.40)
    assert restored_expense.total_cost() == pytest.approx(6.04)


def test_expense_line_total_cost_applies_purchase_component_markup(tmp_path: Path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    expense = ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40)

    # Default "Purchase Component" Op Type markup is 10%: raw $6.04 * 1.10 = $6.644.
    assert expense.markup_factor(rates) == pytest.approx(1.1)
    assert expense.total_cost(rates) == pytest.approx(6.04 * 1.1)
    # Without rates (or for a flat-cost line), no markup is applied.
    assert expense.total_cost() == pytest.approx(6.04)


def test_expense_line_flat_cost_is_never_marked_up(tmp_path: Path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    expense = ExpenseLine(name="Outside Heat Treat", cost=2.0)

    assert expense.markup_factor(rates) == pytest.approx(1.0)
    assert expense.total_cost(rates) == pytest.approx(2.0)


def test_part_build_part_cost_marks_up_purchased_components_but_not_labor(tmp_path: Path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    part_build = PartBuild(
        operation_lines=[OperationLine(op_type="Mill", total_minutes=10, line_charge=0.0)],
        expense_lines=[
            ExpenseLine(name="Material", cost=3.0),
            ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40),
        ],
    )

    labor = part_build.total_labor_cost(rates)
    expenses = part_build.total_expense_cost(rates)
    # 3.0 flat + (6.04 marked up by 1.10) = 3.0 + 6.644
    assert expenses == pytest.approx(3.0 + 6.04 * 1.1)
    assert part_build.part_cost(rates) == pytest.approx(labor + expenses)


def test_part_build_store_preserves_purchased_component_expense(selected_database):
    part_build = PartBuild(
        part_number="ABC-123",
        expense_lines=[
            ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40)
        ],
    )

    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    restored_expense = restored.expense_lines[0]
    assert restored_expense.is_purchased_component is True
    assert restored_expense.total_cost() == pytest.approx(6.04)


def test_part_build_store_preserves_linked_operation_expense_and_clones_relation(selected_database, tmp_path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    rates.save(
        120,
        [OperationRate(name="Outsource - Heat Treat", shop_rate_ratio=0, markup=1.1, value_add=False)],
    )
    operation = OperationLine(op_type="Outsource - Heat Treat", line_charge=10)
    part_build = PartBuild(part_number="ABC-123", operation_lines=[operation])
    part_build.sync_non_value_add_expenses(rates)

    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    assert restored.expense_lines[0].linked_operation_id == restored.operation_lines[0].entity_id
    assert restored.expense_lines[0].cost == pytest.approx(11.0)

    original_operation_id = restored.operation_lines[0].entity_id
    copied_id = PartBuildStore.save(restored, as_new=True)
    copied = PartBuildStore.load(copied_id)
    assert copied is not None
    assert copied.expense_lines[0].linked_operation_id == copied.operation_lines[0].entity_id
    assert copied.expense_lines[0].linked_operation_id != original_operation_id


def test_part_build_store_migrates_existing_database_missing_expense_component_columns(selected_database):
    from qms_common.database import open_connection

    # Simulate a database saved before purchased-component expenses existed.
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        connection.execute("ALTER TABLE part_build_expenses DROP COLUMN package_quantity")
        connection.execute("ALTER TABLE part_build_expenses DROP COLUMN assembly_quantity")
        connection.execute("ALTER TABLE part_build_expenses DROP COLUMN cost_per_package")
        connection.execute("ALTER TABLE part_build_expenses DROP COLUMN linked_operation_id")

    part_build = PartBuild(
        part_number="ABC-123",
        expense_lines=[
            ExpenseLine(name="Screws", package_quantity=10, assembly_quantity=1, cost_per_package=60.40)
        ],
    )
    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    assert restored.expense_lines[0].total_cost() == pytest.approx(6.04)


def test_expense_line_total_cost_computes_bar_stock_cost():
    # 48 parts cut from a $185.00 bar: $185.00 / 48 = $3.8541666...
    expense = ExpenseLine(name="Shaft Stock", parts_per_container=48, cost_per_container=185.00, stock_kind="bar")

    assert expense.is_container_stock is True
    assert expense.is_purchased_component is False
    assert expense.total_cost() == pytest.approx(185.00 / 48)


def test_expense_line_total_cost_computes_plate_stock_cost():
    # 288 parts cut from a $9600.00 plate (matches the workbook's PURCHASE PLATE STOCK block).
    expense = ExpenseLine(
        name="Plate Stock", parts_per_container=288, cost_per_container=9600.00, stock_kind="plate"
    )

    assert expense.is_container_stock is True
    assert expense.total_cost() == pytest.approx(9600.00 / 288)


def test_expense_line_total_cost_applies_purchase_stock_markup(tmp_path: Path):
    rates = OperationRates(data_path=tmp_path / "operation_rates.json")
    expense = ExpenseLine(name="Plate Stock", parts_per_container=288, cost_per_container=9600.00, stock_kind="plate")

    # Default "Purchase Stock" Op Type markup is 10%: raw $33.33... * 1.10.
    assert expense.markup_factor(rates) == pytest.approx(1.1)
    assert expense.total_cost(rates) == pytest.approx((9600.00 / 288) * 1.1)


def test_expense_line_round_trips_bar_stock_through_dict():
    part_build = PartBuild(
        expense_lines=[
            ExpenseLine(
                name="Shaft Stock",
                parts_per_container=48,
                cost_per_container=185.00,
                stock_kind="bar",
                bar_length_ft=12,
                bar_length_in=0,
                cut_length_in=1.5,
            )
        ]
    )

    restored = PartBuild.from_dict(part_build.to_dict())

    assert len(restored.expense_lines) == 1
    restored_expense = restored.expense_lines[0]
    assert restored_expense.is_container_stock is True
    assert restored_expense.stock_kind == "bar"
    assert restored_expense.parts_per_container == pytest.approx(48)
    assert restored_expense.cost_per_container == pytest.approx(185.00)
    assert restored_expense.bar_length_ft == pytest.approx(12)
    assert restored_expense.cut_length_in == pytest.approx(1.5)
    assert restored_expense.total_cost() == pytest.approx(185.00 / 48)


def test_part_build_store_preserves_plate_stock_expense(selected_database):
    part_build = PartBuild(
        part_number="ABC-123",
        expense_lines=[
            ExpenseLine(
                name="Plate Stock",
                parts_per_container=288,
                cost_per_container=9600.00,
                stock_kind="plate",
                part_dimension_x=2,
                part_dimension_y=3,
                plate_dimension_x=24,
                plate_dimension_y=48,
            )
        ],
    )

    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    restored_expense = restored.expense_lines[0]
    assert restored_expense.is_container_stock is True
    assert restored_expense.stock_kind == "plate"
    assert restored_expense.part_dimension_x == pytest.approx(2)
    assert restored_expense.plate_dimension_x == pytest.approx(24)
    assert restored_expense.total_cost() == pytest.approx(9600.00 / 288)


def test_part_build_store_migrates_existing_database_missing_container_stock_columns(selected_database):
    from qms_common.database import open_connection

    # Simulate a database saved before bar/plate-stock expenses existed.
    with open_connection(selected_database) as connection:
        ensure_schema(connection)
        for column in (
            "parts_per_container",
            "cost_per_container",
            "stock_kind",
            "bar_length_ft",
            "bar_length_in",
            "cut_length_in",
            "part_dimension_x",
            "part_dimension_y",
            "plate_dimension_x",
            "plate_dimension_y",
        ):
            connection.execute(f"ALTER TABLE part_build_expenses DROP COLUMN {column}")

    part_build = PartBuild(
        part_number="ABC-123",
        expense_lines=[
            ExpenseLine(name="Shaft Stock", parts_per_container=48, cost_per_container=185.00, stock_kind="bar")
        ],
    )
    PartBuildStore.save(part_build)
    restored = PartBuildStore.load(part_build.entity_id)

    assert restored is not None
    assert restored.expense_lines[0].total_cost() == pytest.approx(185.00 / 48)


def test_operation_rates_seeds_defaults_on_first_use(tmp_path: Path):
    store = OperationRates(data_path=tmp_path / "config" / "operation_rates.json")

    shop_rate, operations = store.load()

    assert shop_rate > 0
    assert len(operations) > 0
    assert (tmp_path / "config" / "operation_rates.json").exists()
    names = store.get_names()
    assert "Mill" in names
    assert "Turn" in names


def test_operation_rates_get_rate_returns_none_for_unknown_name(tmp_path: Path):
    store = OperationRates(data_path=tmp_path / "operation_rates.json")

    assert store.get_rate("Not A Real Op") is None


def test_operation_rates_cost_per_min_derives_from_shop_rate_and_ratio(tmp_path: Path):
    store = OperationRates(data_path=tmp_path / "operation_rates.json")
    store.load()  # seed defaults first
    store.save(150.0, [OperationRate(name="Mill", shop_rate_ratio=0.5, min_charge=0.0, markup=1.0)])

    assert store.get_shop_rate() == pytest.approx(150.0)
    assert store.cost_per_hour("Mill") == pytest.approx(75.0)  # 150 * 0.5
    assert store.cost_per_min("Mill") == pytest.approx(1.25)  # 75 / 60


def test_operation_rates_updating_shop_rate_reprices_every_operation(tmp_path: Path):
    store = OperationRates(data_path=tmp_path / "operation_rates.json")
    store.save(
        100.0,
        [
            OperationRate(name="Mill", shop_rate_ratio=1.0),
            OperationRate(name="Saw Cut", shop_rate_ratio=0.5),
        ],
    )
    assert store.cost_per_hour("Mill") == pytest.approx(100.0)
    assert store.cost_per_hour("Saw Cut") == pytest.approx(50.0)

    # Bump the shop rate once - every operation re-prices without touching its ratio.
    shop_rate, operations = store.load()
    store.save(120.0, operations)

    assert store.cost_per_hour("Mill") == pytest.approx(120.0)
    assert store.cost_per_hour("Saw Cut") == pytest.approx(60.0)


def test_operation_rates_save_and_reload_round_trip(tmp_path: Path):
    store = OperationRates(data_path=tmp_path / "operation_rates.json")
    store.load()  # seed defaults first

    custom_rates = [OperationRate(name="Mill", shop_rate_ratio=1.25, min_charge=0.0, markup=1.0)]
    store.save(110.0, custom_rates)

    reloaded = OperationRates(data_path=tmp_path / "operation_rates.json")
    rate = reloaded.get_rate("Mill")
    assert rate is not None
    assert rate.shop_rate_ratio == pytest.approx(1.25)
    assert reloaded.get_shop_rate() == pytest.approx(110.0)


def test_operation_rates_round_trip_min_cost_and_is_service(tmp_path: Path):
    store = OperationRates(data_path=tmp_path / "operation_rates.json")
    store.load()  # seed defaults first

    store.save(
        120.0,
        [
            OperationRate(
                name="Finish - Black Ox",
                shop_rate_ratio=0.0,
                min_charge=200.0,
                min_cost=1.0,
                markup=1.2,
                value_add=False,
                is_service=True,
            )
        ],
    )

    reloaded = OperationRates(data_path=tmp_path / "operation_rates.json")
    rate = reloaded.get_rate("Finish - Black Ox")
    assert rate is not None
    assert rate.min_cost == pytest.approx(1.0)
    assert rate.is_service is True


def test_default_operation_rates_are_stored_in_the_shared_database(selected_database):
    rates = OperationRates()
    shop_rate, operations = rates.load()
    assert shop_rate > 0
    assert any(operation.name == "Mill" for operation in operations)
    assert rates.get_rate("Mill").value_add is True
    assert rates.get_rate("Purchase Component").value_add is False
    assert rates.get_rate("Finish - Anodize").value_add is False
    assert rates.get_rate("Finish - Anodize").is_service is False

    rates.save(
        150.0,
        [
            OperationRate(name="Mill", shop_rate_ratio=0.5, min_charge=2.0, markup=1.1),
            OperationRate(
                name="Finish - Black Ox",
                shop_rate_ratio=0,
                min_charge=200.0,
                min_cost=1.0,
                markup=1.2,
                value_add=False,
                is_service=True,
            ),
        ],
    )
    reloaded = OperationRates()

    assert reloaded.get_shop_rate() == pytest.approx(150.0)
    assert reloaded.cost_per_hour("Mill") == pytest.approx(75.0)
    assert reloaded.get_rate("Mill").min_charge == pytest.approx(2.0)
    black_ox = reloaded.get_rate("Finish - Black Ox")
    assert black_ox.min_cost == pytest.approx(1.0)
    assert black_ox.is_service is True


def test_operation_rate_reads_take_the_write_lock_only_to_seed_defaults(selected_database, monkeypatch):
    from part_builder import operation_rates

    locks = []
    take_lock = operation_rates.begin_write
    monkeypatch.setattr(operation_rates, "begin_write", lambda connection: locks.append(1) or take_lock(connection))

    OperationRates().load()
    assert locks == [1]
    rates = OperationRates()
    assert rates.get_rate("Mill") is not None and rates.get_names()
    assert locks == [1]


def test_operation_rates_migrates_existing_database_with_legacy_rate_columns(selected_database):
    with open_connection(selected_database) as connection:
        connection.execute(
            """
            CREATE TABLE operation_rate_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                shop_rate_per_hour REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE operation_rates (
                name TEXT PRIMARY KEY,
                shop_rate_ratio REAL NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO operation_rate_settings (id, shop_rate_per_hour) VALUES (1, 150)"
        )
        connection.execute(
            "INSERT INTO operation_rates (name, shop_rate_ratio) VALUES ('Mill', 0.5)"
        )
        connection.execute(
            "INSERT INTO operation_rates (name, shop_rate_ratio) VALUES ('Purchase Component', 0)"
        )

    rates = OperationRates()
    operation = rates.get_rate("Mill")

    assert rates.get_shop_rate() == pytest.approx(150)
    assert operation is not None
    assert operation.shop_rate_ratio == pytest.approx(0.5)
    assert operation.min_charge == pytest.approx(0.0)
    assert operation.markup == pytest.approx(1.0)
    assert operation.value_add is True
    purchase_component = rates.get_rate("Purchase Component")
    assert purchase_component is not None
    assert purchase_component.value_add is False
    rates.save(
        rates.get_shop_rate(),
        [OperationRate(name="Purchase Component", shop_rate_ratio=0, markup=1.15, value_add=True)],
    )
    assert rates.get_rate("Purchase Component").value_add is True
