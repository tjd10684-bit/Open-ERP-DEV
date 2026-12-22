"""Data model for a customer quote: the customer/quote context and quantity-tier pricing
built on top of a Part Builder :class:`~part_builder.part_model.PartBuild`.

Quote Builder loads a saved part build and snapshots its value-add cost and other charges at
the time the quote is built, rather than re-reading it live - so a quote's pricing stays stable
even if the referenced part build or shop rate changes later. Only value-add work receives the
quantity-tier markup; other charges are added at their already-marked-up cost.

Quantity-tier pricing applies each tier's markup and rounds the resulting sell price upward to
the next $0.50 increment.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from dataclasses import asdict, dataclass, field, replace
from copy import deepcopy
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from uuid import uuid4
from part_builder.part_model import ASSEMBLY_PRICING_POLICIES, component_quantity


QUANTITY_PRESETS: dict[str, tuple[tuple[int, float], ...]] = {
    # Each quantity is paired with the markup in the same Excel column (rows 58-60
    # against row 63 in the Quote Sheet).
    "High": (
        (1, 300),
        (2, 250),
        (5, 200),
        (10, 100),
        (25, 90),
        (50, 80),
        (100, 60),
        (250, 50),
        (300, 40),
    ),
    "Standard": (
        (1, 200),
        (2, 100),
        (5, 90),
        (10, 75),
        (25, 60),
        (50, 50),
        (100, 40),
    ),
    "Low": (
        (1, 100),
        (2, 90),
        (5, 75),
        (10, 60),
        (25, 45),
        (50, 40),
        (100, 35),
        (150, 30),
        (300, 25),
    ),
}

MARKUP_REFERENCE_PERCENTAGES: tuple[float, ...] = (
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

# Default price rounding step: round each Price Each upward to the next multiple of this
# amount. Configurable per installation via Quote Builder's Settings dialog/``QuoteSettingsStore``
# since different customers may want finer or coarser rounding precision.
DEFAULT_ROUNDING_INCREMENT = 0.50


def default_requested_date(today: date | None = None) -> str:
    """Return the date two weekdays after today as an ISO ``YYYY-MM-DD`` string."""
    result = today or date.today()
    business_days = 0
    while business_days < 2:
        result += timedelta(days=1)
        if result.weekday() < 5:
            business_days += 1
    return result.isoformat()


@dataclass
class ServiceOperationSnapshot:
    """One Service-classified build step's pricing inputs, snapshotted from
    :class:`~part_builder.operation_rates.OperationRate` when the quote's part build is loaded.

    Unlike value-add and other non-value-add costs (a single flat per-part number), a Service
    op's per-part cost depends on the quote quantity: see :meth:`QuantityTier.price_each`.
    """

    op_type: str = ""
    min_charge: float = 0.0
    min_cost: float = 0.0
    markup: float = 1.0
    entity_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass
class QuantityTier:
    quantity: int = 1
    markup_percent: float = 0.0
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def raw_price(
        self,
        value_add_cost: float,
        other_cost: float = 0.0,
        service_operations: list[ServiceOperationSnapshot] | None = None,
    ) -> Decimal:
        """Markup value-add work and add other charges plus each Service op's per-quantity
        cost. Leave the result unrounded so an assembly can sum component contributions first.

        Each Service operation line is independent: its minimum job charge is allocated across
        this tier's own quantity, never pooled across multiple lines of the same Op Type.
        """
        cost = Decimal(str(value_add_cost))
        fixed_charges = Decimal(str(other_cost))
        markup_factor = Decimal("1") + Decimal(str(self.markup_percent)) / Decimal("100")
        service_cost = sum(
            (unit_cost * Decimal(str(service_operation.markup))
             for service_operation, unit_cost in self._service_unit_costs(service_operations)),
            Decimal("0"),
        )
        return cost * markup_factor + fixed_charges + service_cost

    def raw_cost(
        self,
        value_add_cost: float,
        other_cost: float = 0.0,
        service_operations: list[ServiceOperationSnapshot] | None = None,
    ) -> Decimal:
        """One part's cost at this tier before any markup: the build cost plus each Service op's
        minimum job charge (or per-unit floor) spread across this tier's quantity."""
        return Decimal(str(value_add_cost)) + Decimal(str(other_cost)) + sum(
            (unit_cost for _service_operation, unit_cost in self._service_unit_costs(service_operations)),
            Decimal("0"),
        )

    def _service_unit_costs(
        self, service_operations: list[ServiceOperationSnapshot] | None,
    ) -> list[tuple[ServiceOperationSnapshot, Decimal]]:
        quantity = Decimal(str(self.quantity)) if self.quantity else Decimal("1")
        return [
            (service_operation, max(Decimal(str(service_operation.min_charge)),
                                    Decimal(str(service_operation.min_cost)) * quantity) / quantity)
            for service_operation in service_operations or []
        ]

    @staticmethod
    def round_price(raw_price: Decimal, rounding_increment: float) -> float:
        increment = Decimal(str(rounding_increment))
        if not increment.is_finite() or increment <= 0:
            raise ValueError("rounding_increment must be greater than zero.")
        rounded_price = (raw_price / increment).to_integral_value(rounding=ROUND_CEILING)
        return float(rounded_price * increment)

    def price_each(
        self, value_add_cost: float, other_cost: float = 0.0,
        service_operations: list[ServiceOperationSnapshot] | None = None,
        rounding_increment: float = DEFAULT_ROUNDING_INCREMENT,
    ) -> float:
        """Round the complete selling price upward to the installation's increment."""
        return self.round_price(self.raw_price(value_add_cost, other_cost, service_operations), rounding_increment)


@dataclass
class BuildCostSnapshot:
    part_build_id: str
    customer: str
    part_number: str
    revision: str
    quantity_per_assembly: int
    value_add_cost: float
    other_cost: float
    service_operations: list[ServiceOperationSnapshot] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> BuildCostSnapshot:
        return cls(
            part_build_id=str(data["part_build_id"]), customer=str(data["customer"]),
            part_number=str(data["part_number"]), revision=str(data["revision"]),
            quantity_per_assembly=component_quantity(data["quantity_per_assembly"]),
            value_add_cost=float(data["value_add_cost"]), other_cost=float(data["other_cost"]),
            service_operations=[ServiceOperationSnapshot(**item) for item in data.get("service_operations", [])],
        )


@dataclass
class QuoteLineItem:
    """One frozen, numbers-only row on a quote: a specific part/quantity combination priced at
    "Add to Quote" time and never recalculated afterward, so an already-quoted line's price
    stays fixed for record-keeping even if the source part build or rates later change.

    A single part can appear on a quote more than once at different quantities (e.g. a customer
    RFQ asking for the same part at both Qty 4 and Qty 8 as two separate priced lines).
    """

    part_number: str = ""
    revision: str = ""
    quantity: int = 1
    markup_percent_applied: float = 0.0
    price_each: float = 0.0
    extended_price: float = 0.0
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    calculated_price_each: float | None = None
    price_overridden: bool = False
    no_quote_reason: str = ""
    assembly_pricing_snapshot: dict = field(default_factory=dict)

    @property
    def is_no_quote(self) -> bool:
        """A line deliberately priced at zero is not being quoted; ``no_quote_reason`` says why."""
        return self.price_overridden and self.price_each == 0

    def override_price(self, value: str, reason: str = "") -> None:
        error = "Price Each must be a non-negative amount with at most two decimal places."
        try:
            price = Decimal(value)
            if not price.is_finite() or price < 0 or price != price.quantize(Decimal("0.01")):
                raise ValueError(error)
            extended = float((price * self.quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        except InvalidOperation as invalid:
            raise ValueError(error) from invalid
        if self.calculated_price_each is None:
            self.calculated_price_each = self.price_each
        self.price_each = float(price)
        self.extended_price = extended
        self.price_overridden = True
        self.no_quote_reason = reason.strip() if price == 0 else ""

    def restore_price(self) -> None:
        if self.calculated_price_each is None:
            return
        self.price_each = self.calculated_price_each
        self.extended_price = float((Decimal(str(self.price_each)) * self.quantity).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP))
        self.price_overridden = False
        self.no_quote_reason = ""


@dataclass
class Quote:
    customer: str = ""
    customer_code: str = ""
    quote_number: str = ""
    date_requested: str = field(default_factory=default_requested_date)
    requested_by: str = ""
    salesperson_id: str = ""
    lead_time_weeks: int = 4
    updated_at: str = ""
    part_number: str = ""
    revision: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    part_build_id: str = ""
    part_build_path: str = ""
    part_cost_snapshot: float = 0.0
    value_add_cost_snapshot: float | None = None
    non_value_add_cost_snapshot: float = 0.0
    quantity_tiers: list[QuantityTier] = field(
        default_factory=lambda: [
            QuantityTier(quantity=quantity, markup_percent=markup)
            for quantity, markup in QUANTITY_PRESETS["Standard"]
        ]
    )
    service_operations: list[ServiceOperationSnapshot] = field(default_factory=list)
    line_items: list[QuoteLineItem] = field(default_factory=list)
    assembly_pricing_policy: str = "component_quantities"
    assembly_costs: list[BuildCostSnapshot] = field(default_factory=list)

    @property
    def pricing_value_add_cost(self) -> float:
        """Legacy quotes have only a total-cost snapshot; treat it as fully value-add."""
        if self.value_add_cost_snapshot is None:
            return self.part_cost_snapshot
        return self.value_add_cost_snapshot

    @property
    def pricing_non_value_add_cost(self) -> float:
        if self.value_add_cost_snapshot is None:
            return 0.0
        return self.non_value_add_cost_snapshot

    def clear_staged_part(self) -> None:
        """Remove the current pricing inputs without changing tiers or frozen quote lines."""
        self.part_number = ""
        self.revision = ""
        self.part_build_id = ""
        self.part_build_path = ""
        self.part_cost_snapshot = 0
        self.value_add_cost_snapshot = None
        self.non_value_add_cost_snapshot = 0
        self.service_operations = []
        self.assembly_costs = []

    def stage_part_build(self, part_build, rates, load=None) -> None:
        """Snapshot ``part_build``'s current costs (priced with ``rates``) as this quote's
        staged part, including its Service ops' pricing inputs.

        Shared by Quote Builder's "Load Part Build" and Invoicing's non-quoted-quantity pricing
        so both price a part build exactly the same way.
        """
        costs = [
            BuildCostSnapshot(
                part_build_id=build.entity_id, customer=build.customer,
                part_number=build.part_number, revision=build.revision,
                quantity_per_assembly=quantity, value_add_cost=build.own_value_add_cost(rates),
                other_cost=build.own_non_value_add_cost(rates, load),
                service_operations=[
                    ServiceOperationSnapshot(
                        op_type=line.op_type, min_charge=rates.get_rate(line.op_type).min_charge,
                        min_cost=rates.get_rate(line.op_type).min_cost,
                        markup=rates.get_rate(line.op_type).markup,
                    )
                    for line in build.operation_lines if line.is_service(rates)
                ],
            )
            for build, quantity in part_build.component_requirements(load)
        ]
        self.part_number = part_build.part_number
        self.revision = part_build.revision
        self.part_build_id = part_build.entity_id
        self.part_build_path = ""
        self.value_add_cost_snapshot = sum(cost.value_add_cost * cost.quantity_per_assembly for cost in costs)
        self.non_value_add_cost_snapshot = sum(cost.other_cost * cost.quantity_per_assembly for cost in costs)
        self.part_cost_snapshot = self.value_add_cost_snapshot + self.non_value_add_cost_snapshot
        self.service_operations = costs[0].service_operations
        self.assembly_pricing_policy = part_build.assembly_pricing_policy
        self.assembly_costs = costs if len(costs) > 1 else []

    def assembly_pricing_snapshot(self) -> dict:
        if not self.assembly_costs:
            return {}
        return {"policy": self.assembly_pricing_policy, "builds": [asdict(cost) for cost in self.assembly_costs]}

    def assembly_breakdown(
        self, tier: QuantityTier, policy: str | None = None,
    ) -> list[tuple[BuildCostSnapshot, int, float, Decimal]]:
        policy = policy or self.assembly_pricing_policy
        if policy not in ASSEMBLY_PRICING_POLICIES:
            raise ValueError("Select a supported assembly pricing policy.")
        rows = []
        for index, cost in enumerate(self.assembly_costs):
            quantity = tier.quantity * cost.quantity_per_assembly
            if index == 0 or policy == "assembly_quantity":
                markup = tier.markup_percent
            elif policy == "commodity":
                markup = 0.0
            else:
                markup = self.markup_percent_for_quantity(quantity)
            contribution = QuantityTier(quantity, markup).raw_price(
                cost.value_add_cost, cost.other_cost, self._component_services(cost, policy),
            ) * cost.quantity_per_assembly
            rows.append((cost, quantity, markup, contribution))
        return rows

    @staticmethod
    def _component_services(cost: BuildCostSnapshot, policy: str) -> list[ServiceOperationSnapshot]:
        if policy == "commodity":
            return [replace(service, min_charge=0.0) for service in cost.service_operations]
        return cost.service_operations

    def tier_cost(self, tier: QuantityTier, *, policy: str | None = None) -> Decimal:
        """Cost of one finished part at ``tier``, on the same basis as :meth:`price_tier`."""
        if not self.assembly_costs:
            return tier.raw_cost(self.pricing_value_add_cost, self.pricing_non_value_add_cost,
                                 self.service_operations)
        policy = policy or self.assembly_pricing_policy
        if policy not in ASSEMBLY_PRICING_POLICIES:
            raise ValueError("Select a supported assembly pricing policy.")
        return sum((
            QuantityTier(tier.quantity * cost.quantity_per_assembly).raw_cost(
                cost.value_add_cost, cost.other_cost, self._component_services(cost, policy),
            ) * cost.quantity_per_assembly
            for cost in self.assembly_costs
        ), Decimal("0"))

    def price_tier(
        self, tier: QuantityTier, rounding_increment: float = DEFAULT_ROUNDING_INCREMENT,
        *, policy: str | None = None,
    ) -> float:
        if not self.assembly_costs:
            return tier.price_each(self.pricing_value_add_cost, self.pricing_non_value_add_cost,
                                   self.service_operations, rounding_increment)
        raw_price = sum((row[3] for row in self.assembly_breakdown(tier, policy)), Decimal("0"))
        return QuantityTier.round_price(raw_price, rounding_increment)

    def price_for_markup(self, tier_index: int, markup: float, rounding_increment: float) -> float:
        """Preview a tier change, including components whose required quantity uses that tier."""
        tiers = self.quantity_tiers.copy()
        tiers[tier_index] = replace(tiers[tier_index], markup_percent=markup)
        return replace(self, quantity_tiers=tiers).price_tier(tiers[tier_index], rounding_increment)

    def apply_quantity_preset(self, preset_name: str) -> None:
        try:
            quantities = QUANTITY_PRESETS[preset_name]
        except KeyError as error:
            raise ValueError(f"Unknown quantity preset: {preset_name}") from error
        existing = {tier.quantity: tier for tier in self.quantity_tiers}
        self.quantity_tiers = [
            QuantityTier(
                entity_id=existing[quantity].entity_id if quantity in existing else str(uuid4()),
                quantity=quantity,
                markup_percent=markup,
            )
            for quantity, markup in quantities
        ]

    def markup_percent_for_quantity(self, quantity: int) -> float:
        """Return the markup % of the highest-quantity tier at or below ``quantity``.

        Tiers act as a step function, not an interpolation: a quantity between two tiers uses
        the next-lower tier's markup, and a quantity outside the tier range clamps to the
        nearest end (the lowest tier's markup below range, the highest tier's markup above).
        """
        tiers = sorted(self.quantity_tiers, key=lambda tier: tier.quantity)
        if not tiers:
            return 0.0
        applicable = [tier for tier in tiers if tier.quantity <= quantity]
        if applicable:
            return applicable[-1].markup_percent
        return tiers[0].markup_percent

    def price_line_item(
        self, quantity: int, rounding_increment: float = DEFAULT_ROUNDING_INCREMENT
    ) -> tuple[float, float, float]:
        """Preview a line item at ``quantity`` using the currently staged part's cost snapshot.

        Returns ``(markup_percent, price_each, extended_price)``. Reuses the same per-tier
        pricing math as the Quantity & Pricing table, just with a user-entered quantity instead
        of a preset tier quantity. ``rounding_increment`` mirrors the installation-wide Quote
        Builder setting (see ``DEFAULT_ROUNDING_INCREMENT``) so Add to Quote previews round the
        same way as the tier table.
        """
        markup_percent = self.markup_percent_for_quantity(quantity)
        preview_tier = QuantityTier(quantity=quantity, markup_percent=markup_percent)
        price_each = self.price_tier(preview_tier, rounding_increment)
        price_each = float(Decimal(str(price_each)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        extended_price = float(
            (Decimal(str(price_each)) * Decimal(str(quantity))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        )
        return markup_percent, price_each, extended_price

    def add_line_item(
        self, quantity: int, rounding_increment: float = DEFAULT_ROUNDING_INCREMENT
    ) -> QuoteLineItem:
        """Freeze a :class:`QuoteLineItem` for the currently staged part at ``quantity`` and
        append it to :attr:`line_items`. The frozen numbers never change afterward even if the
        staged part build, rates, or quantity tiers are later edited."""
        markup_percent, price_each, extended_price = self.price_line_item(quantity, rounding_increment)
        line_item = QuoteLineItem(
            part_number=self.part_number,
            revision=self.revision,
            quantity=quantity,
            markup_percent_applied=markup_percent,
            price_each=price_each,
            extended_price=extended_price,
            calculated_price_each=price_each,
            assembly_pricing_snapshot=deepcopy({
                **self.assembly_pricing_snapshot(),
                "tiers": [asdict(tier) for tier in self.quantity_tiers],
                "rounding_increment": rounding_increment,
            }) if self.assembly_costs else {},
        )
        self.line_items.append(line_item)
        return line_item

    def to_dict(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "customer": self.customer,
            "customer_code": self.customer_code,
            "quote_number": self.quote_number,
            "date_requested": self.date_requested,
            "requested_by": self.requested_by,
            "salesperson_id": self.salesperson_id,
            "lead_time_weeks": self.lead_time_weeks,
            "updated_at": self.updated_at,
            "part_number": self.part_number,
            "revision": self.revision,
            "part_build_id": self.part_build_id,
            "part_build_path": self.part_build_path,
            "part_cost_snapshot": self.part_cost_snapshot,
            "value_add_cost_snapshot": self.value_add_cost_snapshot,
            "non_value_add_cost_snapshot": self.non_value_add_cost_snapshot,
            "assembly_pricing_snapshot": self.assembly_pricing_snapshot(),
            "quantity_tiers": [
                {
                    "entity_id": tier.entity_id,
                    "quantity": tier.quantity,
                    "markup_percent": tier.markup_percent,
                }
                for tier in self.quantity_tiers
            ],
            "service_operations": [
                {
                    "entity_id": service_operation.entity_id,
                    "op_type": service_operation.op_type,
                    "min_charge": service_operation.min_charge,
                    "min_cost": service_operation.min_cost,
                    "markup": service_operation.markup,
                }
                for service_operation in self.service_operations
            ],
            "line_items": [
                {
                    "entity_id": line_item.entity_id,
                    "part_number": line_item.part_number,
                    "revision": line_item.revision,
                    "quantity": line_item.quantity,
                    "markup_percent_applied": line_item.markup_percent_applied,
                    "price_each": line_item.price_each,
                    "extended_price": line_item.extended_price,
                    "calculated_price_each": line_item.calculated_price_each,
                    "price_overridden": line_item.price_overridden,
                    "no_quote_reason": line_item.no_quote_reason,
                    "assembly_pricing_snapshot": deepcopy(line_item.assembly_pricing_snapshot),
                }
                for line_item in self.line_items
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Quote":
        assembly = data.get("assembly_pricing_snapshot", {})
        quote = cls(
            entity_id=str(data.get("entity_id") or uuid4()),
            customer=str(data.get("customer", "")),
            customer_code=str(data.get("customer_code", "")),
            quote_number=str(data.get("quote_number", "")),
            date_requested=str(data.get("date_requested", "")),
            requested_by=str(data.get("requested_by", "")),
            salesperson_id=str(data.get("salesperson_id") or ""),
            lead_time_weeks=data.get("lead_time_weeks", 4),
            updated_at=str(data.get("updated_at", "")),
            part_number=str(data.get("part_number", "")),
            revision=str(data.get("revision", "")),
            part_build_id=str(data.get("part_build_id", "")),
            part_build_path=str(data.get("part_build_path", "")),
            part_cost_snapshot=float(data.get("part_cost_snapshot", 0.0)),
            value_add_cost_snapshot=(
                float(data["value_add_cost_snapshot"])
                if data.get("value_add_cost_snapshot") is not None
                else None
            ),
            non_value_add_cost_snapshot=float(data.get("non_value_add_cost_snapshot", 0.0)),
            assembly_pricing_policy=assembly.get("policy", "component_quantities"),
            assembly_costs=[BuildCostSnapshot.from_dict(item) for item in assembly.get("builds", [])],
            quantity_tiers=[
                QuantityTier(
                    entity_id=str(item.get("entity_id") or uuid4()),
                    quantity=int(item.get("quantity", 1)),
                    markup_percent=float(item.get("markup_percent", 0.0)),
                )
                for item in data.get("quantity_tiers", [])
            ],
            service_operations=[
                ServiceOperationSnapshot(
                    entity_id=str(item.get("entity_id") or uuid4()),
                    op_type=str(item.get("op_type", "")),
                    min_charge=float(item.get("min_charge", 0.0)),
                    min_cost=float(item.get("min_cost", 0.0)),
                    markup=float(item.get("markup", 1.0)),
                )
                for item in data.get("service_operations", [])
            ],
            line_items=[
                QuoteLineItem(
                    entity_id=str(item.get("entity_id") or uuid4()),
                    part_number=str(item.get("part_number", "")),
                    revision=str(item.get("revision", "")),
                    quantity=int(item.get("quantity", 1)),
                    markup_percent_applied=float(item.get("markup_percent_applied", 0.0)),
                    price_each=float(item.get("price_each", 0.0)),
                    extended_price=float(item.get("extended_price", 0.0)),
                    calculated_price_each=(
                        float(item["calculated_price_each"])
                        if item.get("calculated_price_each") is not None
                        else None
                    ),
                    price_overridden=bool(item.get("price_overridden", False)),
                    no_quote_reason=str(item.get("no_quote_reason") or ""),
                    assembly_pricing_snapshot=deepcopy(item.get("assembly_pricing_snapshot", {})),
                )
                for item in data.get("line_items", [])
            ],
        )
        if not quote.quantity_tiers:
            quote.quantity_tiers = [
                QuantityTier(quantity=quantity, markup_percent=markup)
                for quantity, markup in QUANTITY_PRESETS["Standard"]
            ]
        return quote

    def save(self, path: Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Quote":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)
