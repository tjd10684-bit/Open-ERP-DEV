"""Tool catalog items, supplier prices and tool assemblies built from catalog items."""

from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass, field

CUTTER_TYPES = (
    "End Mill", "Ball End Mill", "Bull Nose End Mill", "Drill", "Spot / Center Drill", "Tap", "Thread Mill",
    "Reamer", "Chamfer Mill", "Dovetail Mill", "Slot Mill / Saw", "Face Mill", "Form Tool", "Boring Bar",
    "Probe",
)
HOLDER = "Holder"
COLLET = "Collet"
COMPONENT_TYPES = (HOLDER, COLLET, "Insert", "Pull Stud", "Extension", "Other")
ITEM_TYPES = CUTTER_TYPES + COMPONENT_TYPES
ROLES = ("Cutter", HOLDER, COLLET, "Insert", "Pull Stud", "Extension", "Other")

# Fusion 360 tool "type" -> catalog item type.
FUSION_TYPES = {
    "flat end mill": "End Mill",
    "ball end mill": "Ball End Mill",
    "bull nose end mill": "Bull Nose End Mill",
    "drill": "Drill",
    "center drill": "Spot / Center Drill",
    "spot drill": "Spot / Center Drill",
    "tap right hand": "Tap",
    "tap left hand": "Tap",
    "thread mill": "Thread Mill",
    "reamer": "Reamer",
    "chamfer mill": "Chamfer Mill",
    "counter sink": "Chamfer Mill",
    "dovetail mill": "Dovetail Mill",
    "slot mill": "Slot Mill / Saw",
    "face mill": "Face Mill",
    "boring bar": "Boring Bar",
    "circle segment lens": "Form Tool",
    "circle segment barrel": "Form Tool",
    "circle segment oval": "Form Tool",
    "circle segment taper": "Form Tool",
    "lollipop mill": "Form Tool",
    "tapered mill": "Form Tool",
    "radius mill": "Form Tool",
    "form mill": "Form Tool",
    "counter bore": "Drill",
    "probe": "Probe",
    "holder": HOLDER,
}

_TOLERANCE = 0.0005


def new_id() -> str:
    return str(uuid.uuid4())


def default_role(item_type: str, custom_types: dict[str, bool] | None = None) -> str:
    """Assembly role for an item type; ``custom_types`` maps user-added type -> is_component."""
    if item_type in ROLES:
        return item_type
    if item_type in CUTTER_TYPES:
        return "Cutter"
    if custom_types and item_type in custom_types:
        return "Other" if custom_types[item_type] else "Cutter"
    return "Other"


def is_builtin_type(name: str) -> bool:
    return name.strip().casefold() in {item_type.casefold() for item_type in ITEM_TYPES}


def item_types(custom_types: dict[str, bool] | None = None) -> tuple[str, ...]:
    """Built-in cutters, then custom cutters, then built-in components, then custom components."""
    custom = {name: is_component for name, is_component in (custom_types or {}).items() if not is_builtin_type(name)}
    cutters = sorted((name for name, is_component in custom.items() if not is_component), key=str.casefold)
    components = sorted((name for name, is_component in custom.items() if is_component), key=str.casefold)
    return (*CUTTER_TYPES, *cutters, *COMPONENT_TYPES, *components)


def format_inches(value: float | None) -> str:
    if value is None:
        return ""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def format_money(value: float | None) -> str:
    return "" if value is None else f"${value:,.2f}"


@dataclass
class SupplierPrice:
    supplier: str = ""
    supplier_part: str = ""
    price: float | None = None
    price_date: str = ""
    is_preferred: bool = False
    entity_id: str = field(default_factory=new_id)
    pack_qty: int | None = None  # Pieces this line's price buys; None uses the item's pack qty.

    def __post_init__(self) -> None:
        self.supplier = self.supplier.strip()
        self.supplier_part = self.supplier_part.strip()
        self.price_date = self.price_date.strip()
        if self.price is not None and self.price < 0:
            raise ValueError("Price can't be negative.")
        if self.pack_qty is not None:
            self.pack_qty = int(self.pack_qty)
            if self.pack_qty < 1:
                raise ValueError("Pack qty must be at least 1.")


@dataclass
class ToolItem:
    """One purchasable catalog item: a cutter, holder, collet, insert, pull stud, ..."""

    item_type: str = "End Mill"
    series: str = ""  # Product family within a type, e.g. "Jobber - HSS Black Oxide"; groups the catalog list.
    description: str = ""
    manufacturer: str = ""  # Retained source identity for legacy records and Fusion re-imports.
    manufacturer_part: str = ""
    pack_qty: int = 1
    notes: str = ""
    product_link: str = ""
    is_active: bool = True
    diameter_in: float | None = None
    shank_in: float | None = None
    flutes: int | None = None
    flute_length_in: float | None = None
    overall_length_in: float | None = None
    corner_radius_in: float | None = None
    grade: str = ""
    taper: str = ""
    collet_system: str = ""
    gauge_length_in: float | None = None
    fusion_type: str = ""
    suppliers: list[SupplierPrice] = field(default_factory=list)
    entity_id: str = field(default_factory=new_id)

    def __post_init__(self) -> None:
        for name in ("item_type", "series", "description", "manufacturer", "manufacturer_part", "notes", "product_link",
                     "grade", "taper", "collet_system"):
            setattr(self, name, str(getattr(self, name) or "").strip())
        if int(self.pack_qty) < 1:
            raise ValueError("Pack qty must be at least 1.")
        self.pack_qty = int(self.pack_qty)
        for name in ("diameter_in", "shank_in", "flute_length_in", "overall_length_in", "corner_radius_in",
                     "gauge_length_in"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name.replace('_in', '').replace('_', ' ').capitalize()} can't be negative.")
        if self.flutes is not None and self.flutes < 0:
            raise ValueError("Flutes can't be negative.")

    def label(self) -> str:
        supplier = self.preferred_supplier()
        return self.description or " ".join(part for part in (
            self.item_type, supplier.supplier_part if supplier else "",
        ) if part)

    def duplicate(self) -> ToolItem:
        return dataclasses.replace(
            self, entity_id=new_id(), description=f"{self.description} (copy)".strip(),
            manufacturer="", manufacturer_part="", fusion_type="",
            suppliers=[dataclasses.replace(line, entity_id=new_id()) for line in self.suppliers],
        )

    def preferred_supplier(self) -> SupplierPrice | None:
        """The preferred supplier line, else the cheapest priced one, else the first."""
        preferred = [supplier for supplier in self.suppliers if supplier.is_preferred]
        if preferred:
            return preferred[0]
        priced = [supplier for supplier in self.suppliers if supplier.price is not None]
        if priced:
            return min(priced, key=lambda supplier: supplier.price / self.line_pack_qty(supplier))
        return self.suppliers[0] if self.suppliers else None

    def line_pack_qty(self, supplier: SupplierPrice) -> int:
        """Pieces one supplier line's price buys (its own pack qty, else the item's)."""
        return supplier.pack_qty or self.pack_qty

    def unit_price(self) -> float | None:
        """Price of one piece (a supplier price is per pack of that line's pack qty)."""
        supplier = self.preferred_supplier()
        if supplier is None or supplier.price is None:
            return None
        return supplier.price / self.line_pack_qty(supplier)

    def shank_size(self) -> float | None:
        return self.shank_in if self.shank_in is not None else self.diameter_in

    def size_text(self) -> str:
        if self.item_type == HOLDER:
            parts = [self.taper, self.collet_system]
            if self.gauge_length_in is not None:
                parts.append(f'gauge {format_inches(self.gauge_length_in)}"')
            return " ".join(part for part in parts if part)
        parts = []
        if self.diameter_in is not None:
            parts.append(f'Ø{format_inches(self.diameter_in)}"')
        if self.item_type == COLLET and self.collet_system:
            parts.insert(0, self.collet_system)
        if self.shank_in is not None and self.shank_in != self.diameter_in:
            parts.append(f'shank {format_inches(self.shank_in)}"')
        if self.flutes:
            parts.append(f"{self.flutes} FL")
        if self.flute_length_in:
            parts.append(f'LOC {format_inches(self.flute_length_in)}"')
        if self.corner_radius_in:
            parts.append(f'R{format_inches(self.corner_radius_in)}"')
        if self.overall_length_in:
            parts.append(f'OAL {format_inches(self.overall_length_in)}"')
        return " ".join(parts)

    def problems(self) -> list[str]:
        problems = []
        if not any(supplier.supplier for supplier in self.suppliers):
            problems.append("needs supplier")
        if not any(supplier.supplier_part for supplier in self.suppliers):
            problems.append("needs supplier part #")
        if not self.description:
            problems.append("needs description")
        if self.unit_price() is None:
            problems.append("no price")
        return problems


@dataclass
class Component:
    item_id: str
    quantity: int = 1
    role: str = "Cutter"
    notes: str = ""
    from_fusion: bool = False
    entity_id: str = field(default_factory=new_id)

    def __post_init__(self) -> None:
        if int(self.quantity) < 1:
            raise ValueError("Component quantity must be at least 1.")
        self.quantity = int(self.quantity)
        self.role = self.role.strip() or "Other"
        self.notes = self.notes.strip()


@dataclass
class ToolAssembly:
    name: str = ""
    machine: str = ""
    tool_number: int | None = None
    stick_out_in: float | None = None  # From Fusion (length below holder).
    stick_out_override_in: float | None = None
    notes: str = ""
    fusion_guid: str = ""
    fusion_missing: bool = False
    components: list[Component] = field(default_factory=list)
    entity_id: str = field(default_factory=new_id)
    machine_id: str = ""

    def __post_init__(self) -> None:
        self.name = self.name.strip()
        self.machine = self.machine.strip()
        self.notes = self.notes.strip()
        if self.tool_number is not None and self.tool_number < 0:
            raise ValueError("Tool # can't be negative.")
        for value in (self.stick_out_in, self.stick_out_override_in):
            if value is not None and value < 0:
                raise ValueError("Stick-out can't be negative.")

    def stick_out(self) -> float | None:
        return self.stick_out_override_in if self.stick_out_override_in is not None else self.stick_out_in

    def stick_out_source(self) -> str:
        if self.stick_out_override_in is not None:
            return "override"
        return "Fusion" if self.stick_out_in is not None else ""

    def label(self) -> str:
        number = f"T{self.tool_number} " if self.tool_number else ""
        return f"{number}{self.name or 'Untitled assembly'}"

    def duplicate(self) -> ToolAssembly:
        return ToolAssembly(
            name=f"{self.name} (copy)", machine=self.machine, machine_id=self.machine_id,
            stick_out_in=self.stick_out(), notes=self.notes,
            components=[dataclasses.replace(c, entity_id=new_id(), from_fusion=False) for c in self.components],
        )

    def _items(self, items: dict[str, ToolItem], role: str) -> list[ToolItem]:
        return [items[component.item_id] for component in self.components
                if component.role == role and component.item_id in items]

    def cost(self, items: dict[str, ToolItem]) -> tuple[float, bool]:
        """Total of qty x unit price, and whether every component had a price."""
        total, complete = 0.0, True
        for component in self.components:
            item = items.get(component.item_id)
            price = item.unit_price() if item else None
            if price is None:
                complete = False
            else:
                total += price * component.quantity
        return total, complete

    def problems(self, items: dict[str, ToolItem]) -> list[str]:
        problems = []
        if self.fusion_missing:
            problems.append("no longer in the Fusion library")
        if any(component.item_id not in items for component in self.components):
            problems.append("a component is no longer in the catalog")
        for component in self.components:
            item = items.get(component.item_id)
            if item is not None and not item.is_active:
                problems.append(f"{item.label()} is discontinued")
        cutters = self._items(items, "Cutter")
        holders = self._items(items, HOLDER)
        collets = self._items(items, COLLET)
        if not cutters:
            problems.append("no cutter")
        if not holders and not any(item.item_type == "Probe" for item in cutters):
            problems.append("no holder")
        for holder in holders:
            system = holder.collet_system.casefold()
            if system and not collets:
                problems.append(f"needs a collet ({holder.collet_system})")
            for collet in collets:
                if system and collet.collet_system and collet.collet_system.casefold() != system:
                    problems.append(f"{collet.collet_system} collet doesn't fit the {holder.collet_system} holder")
        for collet in collets:
            for cutter in cutters:
                shank = cutter.shank_size()
                if collet.diameter_in is not None and shank is not None and abs(collet.diameter_in - shank) > _TOLERANCE:
                    problems.append(f'{format_inches(collet.diameter_in)}" collet vs {format_inches(shank)}" shank')
        stick_out = self.stick_out()
        for cutter in cutters:
            if stick_out is not None and cutter.overall_length_in and stick_out >= cutter.overall_length_in:
                problems.append(f'stick-out {format_inches(stick_out)}" is not less than OAL '
                                f'{format_inches(cutter.overall_length_in)}"')
            elif stick_out is not None and cutter.flute_length_in and stick_out < cutter.flute_length_in:
                problems.append(f'stick-out {format_inches(stick_out)}" is shorter than the flute length '
                                f'{format_inches(cutter.flute_length_in)}"')
        if stick_out is None and cutters and holders:
            problems.append("no stick-out")
        return list(dict.fromkeys(problems))


def item_to_dict(item: ToolItem) -> dict:
    return dataclasses.asdict(item)


def assembly_to_dict(assembly: ToolAssembly) -> dict:
    return dataclasses.asdict(assembly)


def assembly_from_dict(data: dict) -> ToolAssembly:
    values = dict(data)
    values["components"] = [Component(**component) for component in values.get("components", [])]
    return ToolAssembly(**values)
