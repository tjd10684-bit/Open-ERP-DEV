"""Pricing a PO line whose ordered quantity was never quoted.

Customers often order a quantity that wasn't one of the quoted breaks, and walk-in/verbal orders
may never have been quoted at all. Rather than blocking those lines, Invoicing prices them on the
spot with the same math as Quote Builder's Quantity & Pricing table (see
``quote_builder.quote_model.QuantityTier.price_each``), from one of two cost bases:

1. The most recently saved Quote whose staged part matches this Customer/Part #/Revision - so the
   new price is consistent with the cost snapshot the customer was originally quoted on.
2. Otherwise, the Part Build for that Part #/Revision (preferring one recorded for this
   customer), priced at today's operation rates.

The resulting Price Each is frozen onto the invoice line like any other, so later cost or rate
changes never alter an already-invoiced price.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from part_builder.operation_rates import OperationRates
from part_builder.persistence import PartBuildStore
from quote_builder.persistence import QuoteStore
from quote_builder.quote_model import DEFAULT_ROUNDING_INCREMENT, QUANTITY_PRESETS, QuantityTier, Quote

QUOTE_TIERS_PRESET = "Quote Tiers"


@dataclass
class PricingBasis:
    """The cost snapshot (carried on a :class:`Quote`) a non-quoted quantity is priced from."""

    quote: Quote
    source: str
    has_quote_tiers: bool = False

    @property
    def preset_names(self) -> list[str]:
        names = list(QUANTITY_PRESETS)
        return [QUOTE_TIERS_PRESET, *names] if self.has_quote_tiers else names

    @property
    def default_preset(self) -> str:
        return QUOTE_TIERS_PRESET if self.has_quote_tiers else "Standard"

    def preset_markup(self, preset_name: str, quantity: int) -> float:
        """Markup % ``preset_name`` assigns to ``quantity`` (step function, like Quote Builder)."""
        if preset_name == QUOTE_TIERS_PRESET:
            return self.quote.markup_percent_for_quantity(quantity)
        try:
            tiers = QUANTITY_PRESETS[preset_name]
        except KeyError as error:
            raise ValueError(f"Unknown markup preset: {preset_name}") from error
        preset_quote = Quote(
            quantity_tiers=[QuantityTier(quantity=tier_quantity, markup_percent=markup) for tier_quantity, markup in tiers]
        )
        return preset_quote.markup_percent_for_quantity(quantity)

    def price_each(
        self, quantity: int, markup_percent: float, rounding_increment: float = DEFAULT_ROUNDING_INCREMENT,
        *, preset_name: str | None = None,
    ) -> float:
        quote = self.quote
        if preset_name is not None and preset_name != QUOTE_TIERS_PRESET:
            quote = replace(quote, quantity_tiers=list(quote.quantity_tiers))
            quote.apply_quantity_preset(preset_name)
        return quote.price_tier(QuantityTier(quantity=quantity, markup_percent=markup_percent), rounding_increment)


def _find_part_build_id(
    customer: str, part_number: str, revision: str, part_store=PartBuildStore,
) -> str | None:
    return part_store.find_id(customer, part_number, revision)


def find_pricing_basis(
    customer: str,
    part_number: str,
    revision: str,
    *,
    quote_store=QuoteStore,
    part_store=PartBuildStore,
    rates: OperationRates | None = None,
) -> PricingBasis | None:
    """Cost basis for pricing ``part_number``/``revision`` for ``customer``, or ``None`` if there
    is neither a saved Quote nor a Part Build to price it from."""
    quote = quote_store.find_latest_for_part(customer, part_number, revision)
    if quote is not None and (quote.part_build_id or quote.part_build_path or quote.part_cost_snapshot):
        return PricingBasis(
            quote=quote,
            source=f"Quote {quote.quote_number or '(unnumbered)'} cost snapshot",
            has_quote_tiers=bool(quote.quantity_tiers),
        )

    part_build_id = _find_part_build_id(customer, part_number, revision, part_store)
    if part_build_id is None:
        return None
    part_build = part_store.load(part_build_id)
    if part_build is None:
        return None
    staged = Quote(customer=customer)
    staged.stage_part_build(
        part_build,
        rates if rates is not None else OperationRates(),
        load=part_store.load,
    )
    return PricingBasis(
        quote=staged,
        source=f"Part Build {part_build.part_number} Rev {part_build.revision or '-'} (current costs)",
    )
