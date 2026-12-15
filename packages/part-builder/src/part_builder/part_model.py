"""Data model for a Part Builder "part build": how a part is manufactured, and what it costs
to build one - independent of who it's quoted to or how many are ordered.

This recreates a scoped-down version of the "Quote Sheet" tab in TRAVELER QUOTE 7_1 .xlsx:

* One ordered build-step list stores costed operations, charge-only lines, and note-only
  production instructions. Op Types derive their $/min from a single persistent Shop Rate
  via :mod:`.operation_rates`.
* Additional Expenses is a list of named, part-specific cost lines (material, outside
  processing, packaging, ...). Purchased components can derive an allocated cost from package
  quantities and apply the Purchase Component service markup; bar/plate stock has yield
  calculators. Tooling churn uses copied operation-type wear estimates and current build times.

Customer/quote context and quantity-tier pricing live in Quote Builder, which loads a saved
``PartBuild`` by path and adds its own markup/quantity logic on top.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4
from tooling_library.churn import ChurnProfile, checked_number
from qms_common.number_input import positive_whole_number

from .operation_rates import (
    PURCHASE_COMPONENT_OP_TYPE,
    PURCHASE_STOCK_OP_TYPE,
    SUB_COMPONENT_OP_TYPE,
    OperationRates,
    validate_work_center,
)

ASSEMBLY_PRICING_POLICIES = {
    "component_quantities": "Component quantities",
    "assembly_quantity": "Assembly quantity",
    "commodity": "Commodity",
}


def component_quantity(value: object) -> int:
    return positive_whole_number(str(value), "Quantity per assembly")


@dataclass
class OperationLine:
    op_type: str = ""
    description: str = ""
    total_minutes: float = 0.0
    line_charge: float = 0.0
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    work_center: str = ""

    def __post_init__(self) -> None:
        validate_work_center(self.work_center)
        if self.work_center and not self.op_type.strip():
            raise ValueError("Only operation steps can have a work-center override.")

    @property
    def step_kind(self) -> str:
        """Classify the row without changing the readable JSON representation."""
        if self.op_type.strip():
            return "operation"
        if self.line_charge:
            return "charge"
        return "note"

    @property
    def is_purchase_stock(self) -> bool:
        return self.op_type.strip().casefold() == PURCHASE_STOCK_OP_TYPE.casefold()

    @property
    def is_sub_component(self) -> bool:
        return self.op_type.strip().casefold() == SUB_COMPONENT_OP_TYPE.casefold()

    def cost_per_min(self, rates: OperationRates) -> float:
        if not self.op_type.strip():
            return 0.0
        return rates.cost_per_min(self.op_type)

    def raw_op_total(self, rates: OperationRates) -> float:
        if self.is_purchase_stock or self.is_sub_component or self.is_service(rates):
            return 0.0
        return self.total_minutes * self.cost_per_min(rates) + self.line_charge

    def is_value_add(self, rates: OperationRates) -> bool:
        if not self.op_type.strip() or self.is_sub_component:
            return False
        operation = rates.get_rate(self.op_type)
        return operation.value_add if operation is not None else False

    def is_service(self, rates: OperationRates) -> bool:
        """True for an outside Service Op Type (e.g. "Finish - Black Ox") priced with a
        quantity-dependent minimum charge/minimum cost floor in Quote Builder - see
        ``OperationRate.is_service``. These lines have no time or line charge of their own in
        Part Builder's quantity-independent cost model; the actual cost is only known once a
        quote quantity is chosen.
        """
        if not self.op_type.strip() or self.is_sub_component:
            return False
        operation = rates.get_rate(self.op_type)
        return operation.is_service if operation is not None else False

    def op_total(self, rates: OperationRates) -> float:
        """Return this line's per-part charge, including non-value-add Service Markup.

        Minimum charges are job-level amounts and need quote quantity to allocate per part, so
        they are deliberately not applied in this quantity-independent build model.
        """
        raw_total = self.raw_op_total(rates)
        if not self.op_type.strip():
            return raw_total
        operation = rates.get_rate(self.op_type)
        if operation is None or operation.value_add:
            return raw_total
        return raw_total * operation.markup


@dataclass
class ExpenseLine:
    """One part-specific additional cost, e.g. Material, Outside Heat Treat, Packaging.

    A generated non-value-add operation charge stores its source step in
    ``linked_operation_id`` and its already-marked-up amount as a flat cost.

    Supports flat, purchased-component, stock and linked Sub Component entry:

    * Flat cost - ``cost`` is entered directly (e.g. "Outside Heat Treat: $2.00").
    * Purchased component - the part only consumes part of a purchased package (e.g. screws,
      o-rings, bearings bought in a box of several). ``package_quantity`` is how many units
      come in one package, ``assembly_quantity`` is how many of those units this part uses, and
      ``cost_per_package`` is the cost of the whole package as purchased. :meth:`raw_cost`
      derives just the cost of the units this part consumes. This recreates the original
      workbook's "PURCHASE COMPONENT" block: Cost per Asm = Cost per Pkg / Pkg Qty * Asm Qty.
    * Bar stock / Plate stock - a part is cut from a purchased bar or plate that yields several
      parts. ``parts_per_container`` is how many parts one bar/plate yields and
      ``cost_per_container`` is that bar/plate's purchase cost; :meth:`raw_cost` derives
      ``cost_per_container / parts_per_container``. ``stock_kind`` ("bar" or "plate") only
      affects which quick-calculator the GUI shows to help derive ``parts_per_container`` - the
      underlying math is identical for both, recreating the workbook's "PURCHASE BAR STOCK" and
      "PURCHASE PLATE STOCK" blocks. The quick-calculator's own raw inputs (bar length/cut
      length, or part/plate dimensions) are also persisted so the dialog can be reopened and
      re-derived rather than losing the original numbers behind a typed-in result.

    * Sub Component - ``component_build_id`` links to a saved manufactured part and
      ``component_quantity`` is its quantity per assembly. Current costs retain their original
      value-add/other classification; no additional purchased-component markup is applied.

    Unlike value-add operations (Mill, Turn, Inspect, ...), purchased components and bar/plate
    stock are a vendor's material being resold, not shop labor - the workbook applies an Op
    Type's Service Markup on top of the raw cost to get the amount actually charged: purchased
    components use ``PURCHASE_COMPONENT_OP_TYPE``'s markup, bar/plate stock uses
    ``PURCHASE_STOCK_OP_TYPE``'s markup (both in :mod:`.operation_rates`, 15% by default).
    :meth:`total_cost` applies the relevant markup when given ``rates``; flat-cost lines are
    never marked up here.
    """

    name: str = ""
    cost: float = 0.0
    package_quantity: float = 0.0
    assembly_quantity: float = 0.0
    cost_per_package: float = 0.0
    # Bar/plate stock: raw_cost = cost_per_container / parts_per_container. stock_kind is
    # "bar" or "plate" and only selects which quick-calculator the GUI shows.
    parts_per_container: float = 0.0
    cost_per_container: float = 0.0
    stock_kind: str = ""
    # Quick-calculator raw inputs, persisted so the GUI can re-derive parts_per_container
    # instead of losing the original numbers behind a typed-in result.
    bar_length_ft: float = 0.0
    bar_length_in: float = 0.0
    cut_length_in: float = 0.0
    part_dimension_x: float = 0.0
    part_dimension_y: float = 0.0
    plate_dimension_x: float = 0.0
    plate_dimension_y: float = 0.0
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    linked_operation_id: str | None = None
    # None is an ordinary expense; "" is an unfinished Sub Component selection.
    component_build_id: str | None = None
    component_quantity: int = 1

    def __post_init__(self) -> None:
        if self.package_quantity < 0:
            raise ValueError("Pkg Qty cannot be negative.")
        if self.assembly_quantity < 0:
            raise ValueError("Asm Qty cannot be negative.")
        if self.cost_per_package < 0:
            raise ValueError("Cost per Pkg cannot be negative.")

    @property
    def is_purchased_component(self) -> bool:
        return self.package_quantity > 0

    @property
    def is_sub_component(self) -> bool:
        return self.component_build_id is not None

    def load_component(
        self, load: Callable[[str], PartBuild | None] | None = None,
    ) -> PartBuild:
        component_quantity(self.component_quantity)
        if not self.component_build_id:
            raise ValueError(f"{self.name or 'Sub Component'}: select a saved component part.")
        if load is None:
            from .persistence import PartBuildStore

            load = PartBuildStore.load
        build = load(self.component_build_id)
        if build is None:
            raise ValueError(f"{self.name or 'Sub Component'}: the linked part no longer exists.")
        return build

    @property
    def is_container_stock(self) -> bool:
        return self.parts_per_container > 0

    def raw_cost(self) -> float:
        """The flat ``cost``, or - for a purchased component or bar/plate stock - the derived
        per-part cost, before any Service Markup is applied."""
        if self.is_sub_component:
            raise ValueError("Sub Component costs require the linked build and operation rates.")
        if self.is_purchased_component:
            return (self.cost_per_package / self.package_quantity) * self.assembly_quantity
        if self.is_container_stock:
            return self.cost_per_container / self.parts_per_container
        return self.cost

    def markup_factor(self, rates: OperationRates | None) -> float:
        """The Service Markup multiplier that applies to this line, or 1.0 (no markup) if this
        is a flat-cost line or ``rates`` wasn't supplied."""
        if rates is None:
            return 1.0
        if self.is_purchased_component:
            operation = rates.get_rate(PURCHASE_COMPONENT_OP_TYPE)
            return operation.markup if operation is not None else 1.0
        if self.is_container_stock:
            operation = rates.get_rate(PURCHASE_STOCK_OP_TYPE)
            return operation.markup if operation is not None else 1.0
        return 1.0

    def total_cost(
        self, rates: OperationRates | None = None,
        *, load_component: Callable[[str], PartBuild | None] | None = None,
    ) -> float:
        """This line's contribution to Part Cost: :meth:`raw_cost`, marked up by the relevant
        Op Type's Service Markup when ``rates`` is supplied and this is a purchased component
        or bar/plate stock line."""
        if self.is_sub_component:
            if rates is None:
                raise ValueError("Operation rates are required to cost a Sub Component.")
            return self.load_component(load_component).part_cost(
                rates, load=load_component,
            ) * component_quantity(self.component_quantity)
        return self.raw_cost() * self.markup_factor(rates)


@dataclass
class PartBuild:
    part_number: str = ""
    revision: str = ""
    description: str = ""
    # Free-text for now, matching Quote Builder's Customer field; both are candidates for a
    # future Customer Registry-backed selector (see ENTITY_KEYS.md). Recorded here so a saved
    # part build can be found/sorted by customer before a quote (which also records it) exists.
    customer: str = ""
    operation_lines: list[OperationLine] = field(default_factory=list)
    expense_lines: list[ExpenseLine] = field(default_factory=list)
    tooling_churn: list[ChurnProfile] = field(default_factory=list)
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    status: str = "Active"
    status_changed_at: str = ""
    status_changed_by: str = ""
    status_reason: str = ""
    assembly_pricing_policy: str = "component_quantities"
    loaded_version: str | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.assembly_pricing_policy not in ASSEMBLY_PRICING_POLICIES:
            raise ValueError("Select a supported assembly pricing policy.")

    @property
    def is_obsolete(self) -> bool:
        return self.status == "Obsolete"

    def total_minutes(self) -> float:
        return sum(
            line.total_minutes
            for line in self.operation_lines
            if line.step_kind == "operation" and not line.is_purchase_stock and not line.is_sub_component
        )

    def total_labor_cost(self, rates: OperationRates) -> float:
        linked_operation_ids = {
            expense.linked_operation_id
            for expense in self.expense_lines
            if expense.linked_operation_id is not None
        }
        return sum(
            line.op_total(rates)
            for line in self.operation_lines
            if line.entity_id not in linked_operation_ids
        )

    def own_value_add_cost(self, rates: OperationRates) -> float:
        return sum(
            line.raw_op_total(rates)
            for line in self.operation_lines
            if line.is_value_add(rates)
        )

    def value_add_cost(
        self, rates: OperationRates, load: Callable[[str], PartBuild | None] | None = None,
    ) -> float:
        return sum(build.own_value_add_cost(rates) * quantity
                   for build, quantity in self.component_requirements(load))

    def non_value_add_operation_cost(self, rates: OperationRates) -> float:
        linked_operation_ids = {
            expense.linked_operation_id
            for expense in self.expense_lines
            if expense.linked_operation_id is not None
        }
        return sum(
            line.op_total(rates)
            for line in self.operation_lines
            if not line.is_value_add(rates) and line.entity_id not in linked_operation_ids
        )

    def total_expense_cost(
        self, rates: OperationRates | None = None,
        load: Callable[[str], PartBuild | None] | None = None,
    ) -> float:
        return sum(line.total_cost(rates, load_component=load) for line in self.expense_lines) \
            + self.tooling_churn_cost()

    def minutes_for_type(self, op_type: str) -> float:
        key = op_type.strip().casefold()
        minutes = sum(checked_number(line.total_minutes, f"{op_type} time")
                      for line in self.operation_lines if line.op_type.strip().casefold() == key
                      and line.step_kind == "operation")
        return checked_number(minutes, f"Total {op_type} time")

    def validate_tooling_churn(self) -> None:
        seen: set[str] = set()
        for profile in self.tooling_churn:
            profile.validate()
            key = profile.op_type.strip().casefold()
            if key in seen:
                raise ValueError(f"Only one tooling-churn breakdown is allowed for {profile.op_type}.")
            seen.add(key)
            self.minutes_for_type(profile.op_type)

    def tooling_churn_cost(self) -> float:
        self.validate_tooling_churn()
        return sum(profile.cost(self.minutes_for_type(profile.op_type)) for profile in self.tooling_churn)

    def sync_non_value_add_expenses(self, rates: OperationRates) -> None:
        """Keep a linked Additional Expense row for every non-value-add operation.

        Every non-value-add operation - including Purchase Stock - automatically has a linked
        Additional Expense row named ``Op# - Op Type``; its name is kept in sync with the
        operation's current position/type on every call. Its cost (and calculator fields) are
        only seeded once, when the row is first created, from the operation's own Total
        Minutes/Line Charge; afterward they're left alone so the user can define (or redefine)
        the actual cost directly in the Additional Expenses dialog, using the Flat/Purchased
        Component/Bar Stock/Plate Stock calculators, without this sync overwriting their work.
        """
        linked_by_operation = {
            expense.linked_operation_id: expense
            for expense in self.expense_lines
            if expense.linked_operation_id is not None
        }
        manual_expenses = [
            expense for expense in self.expense_lines if expense.linked_operation_id is None
        ]
        linked_expenses: list[ExpenseLine] = []
        for op_number, operation in enumerate(self.operation_lines, start=1):
            if not operation.op_type.strip() or operation.is_value_add(rates):
                continue
            expense = linked_by_operation.get(operation.entity_id)
            if expense is None or expense.is_sub_component != operation.is_sub_component:
                expense = ExpenseLine(
                    **({"entity_id": expense.entity_id} if expense is not None else {}),
                    linked_operation_id=operation.entity_id,
                    cost=operation.op_total(rates),
                    component_build_id="" if operation.is_sub_component else None,
                )
            expense.name = f"Op{op_number} - {operation.op_type}"
            linked_expenses.append(expense)
        self.expense_lines = manual_expenses + linked_expenses

    def own_non_value_add_cost(
        self, rates: OperationRates, load: Callable[[str], PartBuild | None] | None = None,
    ) -> float:
        return (self.non_value_add_operation_cost(rates) + self.tooling_churn_cost()
                + sum(line.total_cost(rates, load_component=load)
                      for line in self.expense_lines if not line.is_sub_component))

    def non_value_add_cost(
        self, rates: OperationRates, load: Callable[[str], PartBuild | None] | None = None,
    ) -> float:
        return sum(build.own_non_value_add_cost(rates, load) * quantity
                   for build, quantity in self.component_requirements(load))

    def part_cost(
        self, rates: OperationRates, load: Callable[[str], PartBuild | None] | None = None,
    ) -> float:
        """Fixed per-part cost to build one, before any customer markup: labor + expenses."""
        return sum(
            (build.own_value_add_cost(rates) + build.own_non_value_add_cost(rates, load)) * quantity
            for build, quantity in self.component_requirements(load)
        )

    def component_requirements(
        self, load: Callable[[str], PartBuild | None] | None = None,
    ) -> list[tuple[PartBuild, int]]:
        """Resolve current saved builds, pooling repeated parts across all nested branches.

        Includes this build at quantity one. Quantities are per finished assembly, not net of
        stock. The ancestor path detects cycles without rejecting a part reused in a sibling.
        """
        if self.assembly_pricing_policy not in ASSEMBLY_PRICING_POLICIES:
            raise ValueError("Select a supported assembly pricing policy.")
        if load is None:
            if not any(line.is_sub_component for line in (*self.operation_lines, *self.expense_lines)):
                return [(self, 1)]
            from qms_common.database import open_connection
            from .persistence import PartBuildStore, ensure_schema
            with open_connection() as connection:
                ensure_schema(connection)
                if not connection.in_transaction:
                    connection.execute("BEGIN")
                return self.component_requirements(lambda key: PartBuildStore.load(key, connection=connection))
        builds: dict[str, PartBuild] = {self.entity_id: self}
        quantities: dict[str, int] = {}

        def visit(build: PartBuild, quantity: int, ancestors: tuple[str, ...]) -> None:
            if build.entity_id in ancestors:
                names = [builds[key].part_number or key for key in (*ancestors, build.entity_id)]
                raise ValueError("Circular Sub Component link: " + " -> ".join(names))
            if build.assembly_pricing_policy not in ASSEMBLY_PRICING_POLICIES:
                raise ValueError("Select a supported assembly pricing policy.")
            quantities[build.entity_id] = quantities.get(build.entity_id, 0) + quantity
            operations = {line.entity_id for line in build.operation_lines if line.is_sub_component}
            linked: set[str] = set()
            for expense in build.expense_lines:
                if not expense.is_sub_component:
                    continue
                if expense.linked_operation_id not in operations or expense.linked_operation_id in linked:
                    raise ValueError("Each Sub Component must link to its own Sub Component build step.")
                linked.add(expense.linked_operation_id)
                units = component_quantity(expense.component_quantity)
                key = expense.component_build_id
                if not key:
                    raise ValueError(f"{build.part_number or 'Assembly'} / {expense.name}: select a saved component part.")
                if key not in builds:
                    child = load(key)
                    if child is None:
                        raise ValueError(f"{expense.name}: the linked component part no longer exists ({key}).")
                    builds[key] = child
                visit(builds[key], quantity * units, (*ancestors, build.entity_id))
            if linked != operations:
                raise ValueError("Edit the linked expense for each Sub Component before saving or pricing.")

        visit(self, 1, ())
        return [(builds[key], quantity) for key, quantity in quantities.items()]

    def to_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "part_number": self.part_number,
            "revision": self.revision,
            "description": self.description,
            "customer": self.customer,
            "assembly_pricing_policy": self.assembly_pricing_policy,
            "tooling_churn": [profile.to_dict() for profile in self.tooling_churn],
            "status": self.status,
            "status_changed_at": self.status_changed_at,
            "status_changed_by": self.status_changed_by,
            "status_reason": self.status_reason,
            "operation_lines": [
                {
                    "entity_id": line.entity_id,
                    "op_type": line.op_type,
                    "description": line.description,
                    "total_minutes": line.total_minutes,
                    "line_charge": line.line_charge,
                    "work_center": line.work_center,
                }
                for line in self.operation_lines
            ],
            "expense_lines": [
                {
                    "entity_id": expense.entity_id,
                    "name": expense.name,
                    "cost": expense.cost,
                    "package_quantity": expense.package_quantity,
                    "assembly_quantity": expense.assembly_quantity,
                    "cost_per_package": expense.cost_per_package,
                    "parts_per_container": expense.parts_per_container,
                    "cost_per_container": expense.cost_per_container,
                    "stock_kind": expense.stock_kind,
                    "bar_length_ft": expense.bar_length_ft,
                    "bar_length_in": expense.bar_length_in,
                    "cut_length_in": expense.cut_length_in,
                    "part_dimension_x": expense.part_dimension_x,
                    "part_dimension_y": expense.part_dimension_y,
                    "plate_dimension_x": expense.plate_dimension_x,
                    "plate_dimension_y": expense.plate_dimension_y,
                    "linked_operation_id": expense.linked_operation_id,
                    "component_build_id": expense.component_build_id,
                    "component_quantity": expense.component_quantity,
                }
                for expense in self.expense_lines
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PartBuild":
        return cls(
            entity_id=str(data.get("entity_id") or uuid4()),
            part_number=str(data.get("part_number", "")),
            revision=str(data.get("revision", "")),
            description=str(data.get("description", "")),
            customer=str(data.get("customer", "")),
            assembly_pricing_policy=str(data.get("assembly_pricing_policy", "component_quantities")),
            status=str(data.get("status", "Active")),
            status_changed_at=str(data.get("status_changed_at", "")),
            status_changed_by=str(data.get("status_changed_by", "")),
            status_reason=str(data.get("status_reason", "")),
            loaded_version=data.get("loaded_version"),
            tooling_churn=[ChurnProfile.from_dict(profile) for profile in data.get("tooling_churn", [])],
            operation_lines=[
                OperationLine(
                    entity_id=str(item.get("entity_id") or uuid4()),
                    op_type=str(item.get("op_type", "")),
                    description=str(item.get("description", "")),
                    total_minutes=float(item.get("total_minutes", 0.0)),
                    line_charge=float(item.get("line_charge", 0.0)),
                    work_center=item.get("work_center", ""),
                )
                for item in data.get("operation_lines", [])
            ],
            expense_lines=[
                ExpenseLine(
                    entity_id=str(item.get("entity_id") or uuid4()),
                    name=str(item.get("name", "")),
                    cost=float(item.get("cost", 0.0)),
                    package_quantity=float(item.get("package_quantity", 0.0)),
                    assembly_quantity=float(item.get("assembly_quantity", 0.0)),
                    cost_per_package=float(item.get("cost_per_package", 0.0)),
                    parts_per_container=float(item.get("parts_per_container", 0.0)),
                    cost_per_container=float(item.get("cost_per_container", 0.0)),
                    stock_kind=str(item.get("stock_kind", "")),
                    bar_length_ft=float(item.get("bar_length_ft", 0.0)),
                    bar_length_in=float(item.get("bar_length_in", 0.0)),
                    cut_length_in=float(item.get("cut_length_in", 0.0)),
                    part_dimension_x=float(item.get("part_dimension_x", 0.0)),
                    part_dimension_y=float(item.get("part_dimension_y", 0.0)),
                    plate_dimension_x=float(item.get("plate_dimension_x", 0.0)),
                    plate_dimension_y=float(item.get("plate_dimension_y", 0.0)),
                    linked_operation_id=(
                        str(item["linked_operation_id"])
                        if item.get("linked_operation_id")
                        else None
                    ),
                    component_build_id=item.get("component_build_id"),
                    component_quantity=component_quantity(item.get("component_quantity", 1)),
                )
                for item in data.get("expense_lines", [])
            ],
        )

    def save(self, path: Path) -> None:
        self.validate_tooling_churn()
        self.component_requirements()
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "PartBuild":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)
