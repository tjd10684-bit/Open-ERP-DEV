"""Monthly due-date demand outlook; no database writes or inferred monthly history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from .projection_model import AVERAGE_YEARS, PartRecord


@dataclass(frozen=True)
class DemandMonth:
    month: int
    historical: tuple[int, ...]
    baseline: float
    recorded: int
    additional: float

    @property
    def outlook(self) -> float:
        return self.recorded + self.additional


@dataclass(frozen=True)
class DemandOutlook:
    year: int
    history_years: tuple[int, ...]
    months: tuple[DemandMonth, ...]
    warnings: tuple[str, ...]

    @property
    def baseline(self) -> float:
        return sum(month.baseline for month in self.months)

    @property
    def recorded(self) -> int:
        return sum(month.recorded for month in self.months)

    @property
    def additional(self) -> float:
        return sum(month.additional for month in self.months)

    @property
    def total(self) -> float:
        return self.recorded + self.additional


@dataclass(frozen=True)
class ForecastGroup:
    key: tuple[str, ...]
    customer: str
    part_number: str
    revision: str
    outlook: DemandOutlook


def comparison_values(outlook: DemandOutlook, *, percent: bool = False) -> tuple[float, ...]:
    if percent:
        return tuple(month.outlook / outlook.total * 100 if outlook.total else 0.0 for month in outlook.months)
    return tuple(month.outlook for month in outlook.months)


def grouped_outlooks(
    parts: list[PartRecord], year: int, today: date, *, by: Literal["customer", "part"],
) -> list[ForecastGroup]:
    if by not in ("customer", "part"):
        raise ValueError("Forecast grouping must be customer or part.")
    grouped: dict[tuple[str, ...], list[PartRecord]] = {}
    for part in parts:
        key = part.key[:1] if by == "customer" else part.key
        grouped.setdefault(key, []).append(part)
    results = []
    for key, members in grouped.items():
        first = members[0]
        results.append(ForecastGroup(
            key, first.customer.strip(), first.part_number.strip() if by == "part" else "",
            first.revision.strip() if by == "part" else "",
            demand_outlook(members, year, today),
        ))
    return sorted(results, key=lambda group: (-group.outlook.total, group.key))


def demand_outlook(parts: list[PartRecord], year: int, today: date) -> DemandOutlook:
    if not AVERAGE_YEARS < year <= 9999:
        raise ValueError("Demand outlook year must allow three preceding calendar years (4-9999).")
    history_years = tuple(range(year - AVERAGE_YEARS, year))
    years = (*history_years, year)
    historical = [[0] * AVERAGE_YEARS for _ in range(12)]
    recorded = [0] * 12
    dated_years: set[int] = set()
    undated = 0
    annual_only = 0
    for part in parts:
        quantities = {y: [0] * 12 for y in years}
        for order in part.orders:
            order_year = order.year  # Validate with the standard PO-context error.
            if order_year is None:
                undated += 1
                continue
            if order_year not in quantities:
                continue
            due = date.fromisoformat(order.due_date)
            quantities[order_year][due.month - 1] += order.quantity
            dated_years.add(order_year)
        annual_only += sum(entry.quantity for y, entry in part.history.items() if y in years)
        for index in range(12):
            for offset, y in enumerate(history_years):
                historical[index][offset] += quantities[y][index]
            recorded[index] += quantities[year][index]
    warnings = [
        "Planning estimate, not backlog or a shipment prediction. Recorded demand includes open and closed "
        "PO lines. Missing months contribute zero to the three-year average; source completeness is not verified.",
        "Quantities are recorded order units, which may include lots, assemblies and service charges.",
    ]
    missing = [str(y) for y in history_years if y not in dated_years]
    if missing:
        warnings.append("No dated order detail in baseline year(s): " + ", ".join(missing) + ".")
    unfinished = [str(y) for y in history_years if y >= today.year]
    if unfinished:
        warnings.append("Baseline includes unfinished or future year(s): " + ", ".join(unfinished) + ".")
    if annual_only:
        warnings.append(
            f"{annual_only:,} annual-summary units in {history_years[0]}-{year} excluded: "
            "no monthly dates are available."
        )
    if undated:
        warnings.append(f"{undated:,} order lines excluded because their due dates are missing.")
    if not parts:
        warnings.append("No parts match the customer and search filters.")
    months = tuple(
        DemandMonth(
            index + 1, tuple(historical[index]), sum(historical[index]) / AVERAGE_YEARS,
            recorded[index], max(sum(historical[index]) / AVERAGE_YEARS - recorded[index], 0.0),
        )
        for index in range(12)
    )
    return DemandOutlook(year, history_years, months, tuple(warnings))
