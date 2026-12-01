"""Annual least-squares trends fitted to recorded history, not forecast values."""

from dataclasses import dataclass
from datetime import date

from .inflation import CPI_SOURCE, CPI_SOURCE_URL, dollar_base_year, inflation_factor
from .projection_model import QUANTITY, REVENUE, PartRecord


AVERAGE_PRICE = "average_price"


@dataclass(frozen=True)
class AnnualTrend:
    years: tuple[int, ...]
    actual: tuple[float, ...]
    fitted: tuple[float, ...]
    future_years: tuple[int, ...]
    projected: tuple[float, ...]
    recorded: tuple[float, ...]
    slope: float | None
    warnings: tuple[str, ...]

    @property
    def index_base(self) -> float | None:
        return self.actual[0] if self.actual and self.actual[0] > 0 else None

    def scaled(self, values: tuple[float, ...] | tuple[int, ...], *, indexed: bool) -> tuple[float, ...]:
        if not indexed:
            return tuple(float(value) for value in values)
        if self.index_base is None:
            return ()
        return tuple(value / self.index_base * 100 for value in values)


def annual_trend(
    parts: list[PartRecord], years: tuple[int, ...], horizon: int, today: date, *,
    by: str = QUANTITY, projection_start_year: int | None = None,
    inflation_adjusted: bool = False,
) -> AnnualTrend:
    if not years or tuple(sorted(set(years))) != years or not 1 <= years[0] <= years[-1] <= 9996:
        raise ValueError("Choose an ordered, nonempty set of historical years between 1 and 9996.")
    if horizon not in (1, 2, 3):
        raise ValueError("Choose a projection horizon of 1, 2 or 3 years.")
    if by not in (QUANTITY, REVENUE, AVERAGE_PRICE):
        raise ValueError("Choose quantity or revenue or average price for the trend.")
    if inflation_adjusted and by == QUANTITY:
        raise ValueError("Inflation adjustment applies only to dollar metrics, not quantity.")
    base_year = dollar_base_year(today) if inflation_adjusted else None
    start = years[-1] + 1 if projection_start_year is None else projection_start_year
    if not years[-1] < start <= 10000 - horizon:
        raise ValueError("Projection years must follow the fit years and end by 9999.")
    totals: dict[int, float] = {}
    priced_quantities: dict[int, float] = {}
    order_totals: dict[int, float] = {}
    order_quantities: dict[int, float] = {}
    evidence: set[int] = set()
    undated = 0
    unpriced = 0
    invalid_quantities = 0

    def add(year: int, quantity: int, revenue: float | None, *, is_order: bool = False) -> None:
        nonlocal unpriced, invalid_quantities
        value = quantity if by == QUANTITY else revenue
        if value is None:
            if year in years:
                unpriced += 1
        elif by == AVERAGE_PRICE and quantity <= 0:
            if year in years:
                invalid_quantities += 1
        else:
            totals[year] = totals.get(year, 0) + value
            priced_quantities[year] = priced_quantities.get(year, 0) + quantity
            evidence.add(year)
            if is_order:
                order_totals[year] = order_totals.get(year, 0) + value
                order_quantities[year] = order_quantities.get(year, 0) + quantity

    for part in parts:
        for year, entry in part.history.items():
            add(year, entry.quantity, entry.revenue)
        for order in part.orders:
            year = order.year
            if year is None:
                undated += 1
            else:
                add(year, order.quantity, order.extended_price, is_order=True)
    if by == AVERAGE_PRICE:
        totals = {year: value / priced_quantities[year] for year, value in totals.items()}
        order_totals = {year: value / order_quantities[year] for year, value in order_totals.items()}
    if base_year is not None:
        for year in years:
            if year in evidence:
                totals[year] *= inflation_factor(year, base_year)
    actual = tuple(totals.get(year, 0) for year in years)
    fit_years = [year for year in years if year in evidence]
    future = tuple(range(start, start + horizon))
    measure = "quantities" if by == QUANTITY else "known order values"
    warnings = [
        "Planning estimate, not promised work. Annual totals include annual summaries and open/closed "
        f"PO {measure} by due year, not verified shipments. Source completeness is not verified; "
        "exclude known partial years. Units may include lots, assemblies and services.",
        "Fit uses only selected years with recorded evidence. Missing-evidence years display zero but "
        "are excluded from the fit. Recorded due orders in projected years are a separate reference, "
        "not added to the projection. This is not a historical as-of backtest.",
    ]
    if by != QUANTITY:
        warnings.append(
            "Dollar values are known order values (historical/invoice/quote prices), not accounting revenue "
            "or profit. Unpriced entries are omitted, not treated as zero-price orders. "
            + ("Average price is known dollars divided by their priced quantities, not an unweighted "
               "average of line prices. Annual summaries with revenue use their full recorded quantity. "
               "Changes in order size/mix can affect it."
               if by == AVERAGE_PRICE else "The trend does not separately forecast price changes.")
        )
        if unpriced:
            warnings.append(f"{unpriced} unpriced historical entries/order lines omitted from selected fit years.")
    if invalid_quantities:
        warnings.append(
            f"{invalid_quantities} nonpositive-quantity entries omitted from the average-price fit."
        )
    if base_year is not None:
        warnings.append(
            f"Inflation-adjusted to {base_year} dollars using {CPI_SOURCE}. "
            f"Annual value x CPI({base_year}) / CPI(source year), before fitting. "
            "Bundled annual averages cover 2000-2025; no network connection is needed. "
            "CPI measures consumer purchasing power, not this shop's manufacturing costs. "
            "Projections remain in constant dollars; no future inflation is assumed. "
            "Recorded future-order markers are hidden because future annual CPI is unknown. "
            f"Source series CUUR0000SA0, annual period M13: {CPI_SOURCE_URL}"
        )
    missing = [str(year) for year in years if year not in evidence]
    if missing:
        warnings.append("No recorded evidence; excluded from fit: " + ", ".join(missing) + ".")
    if any(year >= today.year for year in years):
        warnings.append("Selected fit includes an unfinished or future year.")
    if undated:
        warnings.append(f"{undated} undated order lines excluded.")
    slope = None
    fitted: tuple[float, ...] = ()
    projected: tuple[float, ...] = ()
    if len(fit_years) < 2:
        warnings.append("At least two years with recorded evidence are needed to fit a trend.")
    else:
        mean_x = sum(fit_years) / len(fit_years)
        mean_y = sum(totals[year] for year in fit_years) / len(fit_years)
        slope = sum((year - mean_x) * (totals[year] - mean_y) for year in fit_years) / sum(
            (year - mean_x) ** 2 for year in fit_years
        )
        fitted = tuple(mean_y + slope * (year - mean_x) for year in years)
        raw = tuple(mean_y + slope * (year - mean_x) for year in future)
        projected = tuple(max(value, 0.0) for value in raw)
        if any(value < 0 for value in raw):
            warnings.append("Negative projected demand is limited to zero; the fitted annual change is unchanged.")
    if not actual or actual[0] <= 0:
        warnings.append("Indexed growth unavailable: the first selected year's recorded total must be positive.")
    return AnnualTrend(
        years, actual, fitted, future, projected,
        () if inflation_adjusted else tuple(order_totals.get(year, 0) for year in future),
        slope, tuple(warnings),
    )
