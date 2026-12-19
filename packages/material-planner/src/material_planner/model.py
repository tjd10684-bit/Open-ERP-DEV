"""Material plan data and the purchase math.

The planner orders the part lines by hand (using each part's Part Builder stock note as the
guide) and assigns a material to the lines that share a bar. Lines with the same material and
bar length are totalled together (:func:`material_totals`); lines with no material yet are
totalled in one unassigned row with no bar count.

The max cut is the longest blank the CNC program accepts and already covers saw and facing
losses, so a bar holds ``floor(bar length / max cut)`` cuts with no extra allowance.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from uuid import uuid4

_TOLERANCE = 1e-9
UNASSIGNED = "(material not assigned)"
# Light highlight colours, one per material in the order materials first appear in the plan.
MATERIAL_COLORS = (
    "#FFE58F", "#A7D8FF", "#B7EB8F", "#FFADD2", "#D3ADF7", "#FFC069", "#87E8DE", "#E6F28C",
    "#FFA39E", "#ADC6FF", "#D9D9D9", "#F0D5A8",
)


def format_inches(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


def parse_inches(text: str, label: str) -> float:
    try:
        return float(text.strip() or 0)
    except ValueError:
        raise ValueError(f"{label} must be a number of inches.") from None


def parse_bar_length(text: str) -> float:
    """Inches from ``144``, ``144 in``, ``12 ft`` or ``12'``."""
    cleaned = text.strip().casefold().replace('"', "")
    match = re.fullmatch(r"([0-9]*\.?[0-9]+)\s*(ft|feet|foot|'|in|inch|inches)?", cleaned)
    if match is None:
        raise ValueError("Enter the bar length in inches (e.g. 144) or feet (e.g. 12 ft).")
    value = float(match.group(1)) * (12 if match.group(2) in ("ft", "feet", "foot", "'") else 1)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("The bar length must be greater than zero.")
    return value


def normalize_material(text: str) -> str:
    return " ".join(text.split()).casefold()


def _length_key(value: float) -> float:
    return round(value, 4)


@dataclass
class PlanLine:
    part_number: str = ""
    revision: str = ""
    customer: str = ""
    quantity: int = 1
    max_cut_in: float = 0.0
    bar_length_in: float = 0.0
    material: str = ""
    certificate_id: str = ""
    # Where the line came from, e.g. "Blanket PO 78511" or "Manual".
    source: str = "Manual"
    source_order_id: str = ""
    source_line_id: str = ""
    part_build_id: str = ""
    # Import notes such as "No bar stock entry in Part Builder".
    note: str = ""
    # From Part Builder: the Purchase Stock operation's description and the note line after it
    # (e.g. "MMC 89075K17 >> 6FT >> 157.16"), which identifies the bar to buy.
    stock_description: str = ""
    stock_note: str = ""
    entity_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self) -> None:
        if isinstance(self.quantity, bool) or int(self.quantity) != self.quantity or self.quantity <= 0:
            raise ValueError("Quantity must be a whole number greater than zero.")
        self.quantity = int(self.quantity)
        self.max_cut_in = float(self.max_cut_in)
        self.bar_length_in = float(self.bar_length_in)
        for label, value in (("Max cut", self.max_cut_in), ("Bar length", self.bar_length_in)):
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{label} must be zero or a positive number of inches.")

    @property
    def cuts_per_bar(self) -> int:
        if self.max_cut_in <= 0 or self.bar_length_in <= 0:
            return 0
        return math.floor(self.bar_length_in / self.max_cut_in + _TOLERANCE)

    def problems(self) -> list[str]:
        problems = []
        if self.max_cut_in <= 0:
            problems.append("Max cut missing")
        if self.bar_length_in <= 0:
            problems.append("Bar length missing")
        if self.max_cut_in > 0 and self.bar_length_in > 0 and self.cuts_per_bar == 0:
            problems.append("Max cut is longer than the bar")
        return problems


@dataclass
class MaterialPlan:
    name: str = ""
    notes: str = ""
    lines: list[PlanLine] = field(default_factory=list)
    entity_id: str = field(default_factory=lambda: str(uuid4()))
    # Purchase bar length per normalized material, e.g. a supplier's bulk 12 ft bar instead of
    # the Part Builder (quoting) length. Kept with the plan only.
    bar_overrides: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        overrides = {}
        for material, length in self.bar_overrides.items():
            key = normalize_material(str(material))
            length = float(length)
            if not key:
                continue
            if not math.isfinite(length) or length <= 0:
                raise ValueError("A bar length override must be greater than zero.")
            overrides[key] = length
        self.bar_overrides = overrides

    def used_bar_overrides(self) -> dict[str, float]:
        """Overrides for materials still assigned to a line."""
        used = {normalize_material(line.material) for line in self.lines}
        overrides = {normalize_material(str(key)): float(value) for key, value in self.bar_overrides.items()}
        return {key: value for key, value in overrides.items() if key in used and value > 0}

    def sources(self) -> list[str]:
        seen: dict[str, None] = {}
        for line in self.lines:
            seen.setdefault(line.source or "Manual", None)
        return list(seen)


def bars_needed(cuts: list[tuple[float, int]], bar_length_in: float) -> int:
    """Whole bars to hold every cut, packing the longest cuts first.

    ``cuts`` is ``(max cut, quantity)`` pairs. Equal cuts are packed in batches, so large
    blanket quantities stay fast. For a single cut length this is exactly
    ``ceil(quantity / cuts per bar)``.
    """
    if bar_length_in <= 0:
        raise ValueError("Bar length must be greater than zero.")
    remaining: list[float] = []
    totals: dict[float, int] = {}
    for cut, quantity in cuts:
        if cut <= 0:
            raise ValueError("Max cut must be greater than zero.")
        if cut > bar_length_in + _TOLERANCE:
            raise ValueError("Max cut is longer than the bar.")
        totals[cut] = totals.get(cut, 0) + quantity
    for cut in sorted(totals, reverse=True):
        left = totals[cut]
        for index, space in enumerate(remaining):
            if left == 0:
                break
            fit = min(left, math.floor(space / cut + _TOLERANCE))
            if fit:
                remaining[index] = space - fit * cut
                left -= fit
        per_bar = math.floor(bar_length_in / cut + _TOLERANCE)
        while left:
            fit = min(left, per_bar)
            remaining.append(bar_length_in - fit * cut)
            left -= fit
    return len(remaining)


@dataclass
class MaterialTotal:
    material: str
    bar_length_in: float
    lines: list[PlanLine]
    assigned: bool = True
    # True when bar_length_in is the plan's override, not the lines' Part Builder bar length.
    overridden: bool = False

    @property
    def part_builder_lengths(self) -> list[float]:
        return sorted({_length_key(line.bar_length_in) for line in self.lines if line.bar_length_in > 0})

    def cuts_per_bar(self, line: PlanLine) -> int:
        if not self.overridden:
            return line.cuts_per_bar
        if line.max_cut_in <= 0:
            return 0
        return math.floor(self.bar_length_in / line.max_cut_in + _TOLERANCE)

    def line_problems(self, line: PlanLine) -> list[str]:
        if not self.overridden:
            return line.problems()
        if line.max_cut_in <= 0:
            return ["Max cut missing"]
        return [] if self.cuts_per_bar(line) else ["Max cut is longer than the bar"]

    @property
    def quantity(self) -> int:
        return sum(line.quantity for line in self.lines)

    @property
    def max_cuts(self) -> list[float]:
        return sorted({_length_key(line.max_cut_in) for line in self.lines})

    @property
    def total_in(self) -> float:
        return sum(line.quantity * line.max_cut_in for line in self.lines)

    @property
    def total_ft(self) -> float:
        return self.total_in / 12

    def problems(self) -> list[str]:
        problems: list[str] = []
        if not self.assigned:
            problems.append("Assign a material")
        for line in self.lines:
            for problem in self.line_problems(line):
                text = f"{line.part_number or 'Line'}: {problem}"
                if text not in problems:
                    problems.append(text)
        return problems

    @property
    def bars(self) -> int | None:
        if not self.assigned or any(self.line_problems(line) for line in self.lines):
            return None
        return bars_needed([(line.max_cut_in, line.quantity) for line in self.lines], self.bar_length_in)

    @property
    def bar_feet(self) -> float | None:
        bars = self.bars
        return None if bars is None else bars * self.bar_length_in / 12

    @property
    def drop_in(self) -> float | None:
        """Bar length bought but not used by any cut."""
        bars = self.bars
        return None if bars is None else bars * self.bar_length_in - self.total_in


def material_totals(lines: list[PlanLine], bar_overrides: dict[str, float] | None = None) -> list[MaterialTotal]:
    """Totals by (material, bar length) in list order, then one row for unassigned lines.

    A material with a bar length override is one row: all its lines are packed into that bar.
    """
    overrides = {normalize_material(str(key)): value for key, value in (bar_overrides or {}).items()}
    totals: dict[tuple, MaterialTotal] = {}
    unassigned: list[PlanLine] = []
    for line in lines:
        name = " ".join(line.material.split())
        if not name:
            unassigned.append(line)
            continue
        material = normalize_material(name)
        override = overrides.get(material)
        key = (material, None if override else _length_key(line.bar_length_in))
        if key not in totals:
            totals[key] = MaterialTotal(name, override or line.bar_length_in, [], overridden=bool(override))
        totals[key].lines.append(line)
    result = list(totals.values())
    if unassigned:
        lengths = {_length_key(line.bar_length_in) for line in unassigned}
        bar = unassigned[0].bar_length_in if len(lengths) == 1 else 0.0
        result.append(MaterialTotal(UNASSIGNED, bar, unassigned, assigned=False))
    return result


def material_colors(lines: list[PlanLine]) -> dict[str, str]:
    """Highlight colour per normalized material name; the palette repeats after 12 materials."""
    colors: dict[str, str] = {}
    for line in lines:
        key = normalize_material(line.material)
        if key and key not in colors:
            colors[key] = MATERIAL_COLORS[len(colors) % len(MATERIAL_COLORS)]
    return colors


def plan_to_dict(plan: MaterialPlan) -> dict:
    return {
        "entity_id": plan.entity_id, "name": plan.name, "notes": plan.notes,
        "lines": [dict(vars(line)) for line in plan.lines],
        "bar_overrides": dict(sorted(plan.used_bar_overrides().items())),
    }


def plan_from_dict(data: dict) -> MaterialPlan:
    names = set(PlanLine.__dataclass_fields__)
    return MaterialPlan(
        entity_id=str(data.get("entity_id") or uuid4()),
        name=str(data.get("name", "")),
        notes=str(data.get("notes", "")),
        lines=[PlanLine(**{key: value for key, value in line.items() if key in names})
               for line in data.get("lines", [])],
        bar_overrides=dict(data.get("bar_overrides") or {}),
    )
