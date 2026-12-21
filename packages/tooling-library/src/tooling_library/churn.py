"""Time-based consumable wear; prices and tool life are estimate snapshots, not live links."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
import math

from .model import COMPONENT_TYPES, ToolItem, new_id


def consumables(items: dict[str, ToolItem], component_types: set[str] | frozenset[str]) -> dict[str, ToolItem]:
    excluded = ({*COMPONENT_TYPES, *component_types} - {"Insert"}) | {"Probe", ""}
    return {key: item for key, item in items.items() if item.is_active and item.item_type not in excluded}


def checked_number(value: float, label: str, *, minimum: float = 0, positive: bool = False) -> float:
    if not math.isfinite(value) or value < minimum or (positive and value == 0):
        qualifier = "greater than zero" if positive else f"at least {minimum:g}"
        raise ValueError(f"{label} must be a finite number {qualifier}.")
    return value


def duration_minutes(value: str, unit: str = "Minutes", *, optional: bool = False) -> float | None:
    if optional and not value.strip():
        return None
    try:
        minutes = float(value)
    except ValueError:
        raise ValueError("Time must be a number of minutes or hours.") from None
    if unit not in ("Minutes", "Hours"):
        raise ValueError("Choose Minutes or Hours.")
    return checked_number(checked_number(minutes, "Time") * (60 if unit == "Hours" else 1), "Time")


@dataclass
class WearLine:
    item_id: str = ""
    description: str = ""
    supplier: str = ""
    supplier_part: str = ""
    unit_cost: float | None = None
    life_minutes: float | None = None
    usage_percent: float = 0
    fusion_minutes: float | None = None
    quantity: int = 1
    usable_edges: int = 1
    notes: str = ""
    entity_id: str = field(default_factory=new_id)

    @classmethod
    def from_item(cls, item: ToolItem) -> "WearLine":
        supplier = item.preferred_supplier()
        return cls(item_id=item.entity_id, description=item.label(), unit_cost=item.unit_price(),
                   supplier=supplier.supplier if supplier else "",
                   supplier_part=supplier.supplier_part if supplier else "")

    def validate(self) -> None:
        if not self.description.strip():
            raise ValueError("Choose a consumable or enter a description.")
        checked_number(self.usage_percent, "Usage percentage")
        if self.usage_percent > 100:
            raise ValueError("Usage percentage can't exceed 100%.")
        for value, label in ((self.unit_cost, "Replacement price"), (self.life_minutes, "Tool life")):
            if value is None:
                raise ValueError(f"{self.description}: enter {label.lower()}.")
            checked_number(value, label, positive=label == "Tool life")
        if self.fusion_minutes is not None:
            checked_number(self.fusion_minutes, "Fusion tool time")
        for value, label in ((self.quantity, "Quantity replaced together"), (self.usable_edges, "Usable edges")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{label} must be a whole number of at least 1.")

    def tool_minutes(self, operation_minutes: float) -> float:
        checked_number(operation_minutes, "Part Builder time")
        return checked_number(operation_minutes * (self.usage_percent / 100), "Tool time")

    def adjusted_usage(self, total_minutes: float | None) -> bool:
        return (total_minutes is not None and total_minutes > 0 and self.fusion_minutes is not None
                and abs(self.usage_percent - self.fusion_minutes / total_minutes * 100) > 1e-6)

    def life_fraction(self, operation_minutes: float) -> float:
        self.validate()
        assert self.life_minutes is not None
        life = checked_number(self.life_minutes * self.usable_edges, "Total usable life", positive=True)
        return self.tool_minutes(operation_minutes) / life

    def cost(self, operation_minutes: float) -> float:
        fraction = self.life_fraction(operation_minutes)
        assert self.unit_cost is not None
        return checked_number(self.unit_cost * self.quantity * fraction, "Tooling wear cost")


@dataclass
class ChurnProfile:
    name: str = ""
    op_type: str = "Mill"
    fusion_total_minutes: float | None = None
    notes: str = ""
    lines: list[WearLine] = field(default_factory=list)
    entity_id: str = field(default_factory=new_id)

    def validate(self) -> None:
        if not self.op_type.strip():
            raise ValueError("Choose an operation type.")
        if self.fusion_total_minutes is not None:
            checked_number(self.fusion_total_minutes, "Fusion total time", positive=True)
        for line in self.lines:
            line.validate()
        if self.assigned_percent() > 100 + 1e-8:
            raise ValueError("Tool usage totals more than 100%. Adjust the percentages before saving.")

    def assigned_percent(self) -> float:
        return sum(line.usage_percent for line in self.lines)

    def duplicate(self) -> ChurnProfile:
        return replace(self, name=f"{self.name} (copy)", entity_id=new_id(),
                       lines=[replace(line, entity_id=new_id()) for line in self.lines])

    def update_prices(self, items: dict[str, ToolItem]) -> None:
        """Validate the entire refresh before replacing any saved price or supplier."""
        updates = []
        for line in self.lines:
            item = items.get(line.item_id)
            snapshot = WearLine.from_item(item) if item else None
            if snapshot is None or snapshot.unit_cost is None:
                raise ValueError(f"{line.description}: no catalog item or price; edit this estimate manually.")
            checked_number(snapshot.unit_cost, "Catalog price")
            updates.append((line, snapshot))
        for line, snapshot in updates:
            line.unit_cost, line.supplier, line.supplier_part = (
                snapshot.unit_cost, snapshot.supplier, snapshot.supplier_part,
            )

    def calculate_percentages(self) -> None:
        if self.fusion_total_minutes is None:
            raise ValueError("Enter the Fusion total program time first.")
        checked_number(self.fusion_total_minutes, "Fusion total time", positive=True)
        timed = [line for line in self.lines if line.fusion_minutes is not None]
        if not timed:
            raise ValueError("Enter Fusion time for at least one tool first.")
        percentages = []
        for line in timed:
            assert line.fusion_minutes is not None
            checked_number(line.fusion_minutes, "Fusion tool time")
            percentages.append(line.fusion_minutes / self.fusion_total_minutes * 100)
        untouched = sum(line.usage_percent for line in self.lines if line.fusion_minutes is None)
        if sum(percentages) + untouched > 100 + 1e-8:
            raise ValueError("Calculated usage exceeds 100%. Check the Fusion total and tool times.")
        for line, percent in zip(timed, percentages):
            line.usage_percent = percent

    def cost(self, operation_minutes: float) -> float:
        self.validate()
        return sum(line.cost(operation_minutes) for line in self.lines)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "ChurnProfile":
        values = dict(data)
        values["lines"] = [WearLine(**line) for line in values.get("lines", [])]
        return cls(**values)
