# ADR 0012: Multi-line, multi-quantity Quote Lines

**Status:** Accepted
**Date:** 2026-10-03

## Context

A real customer RFQ almost never asks for one part at one quantity. The motivating example (an
email from Sampleton) asked for six different part numbers, each at two separate quantities (e.g.
"SMT520760 - Qty 4 & 8"), and the resulting quote document lists each part/quantity combination
as its own priced line, with its own Price Each and Extended Price - twelve lines total from six
parts.

Quote Builder previously modeled a `Quote` as exactly one part build plus one set of quantity
tiers: useful for working out *what markup to charge at which quantity* for a single part, but
with no way to combine several parts - or the same part at several arbitrary quantities chosen
per customer request, not just the tier presets - into one quote.

## Decision

- Quote Builder's existing Part Build panel, Quantity & Pricing tier table, and Markup Reference
  dialog keep working exactly as before, but are reframed as describing the **currently staged
  part**: whatever part build is loaded right now, used to work out pricing before committing
  anything to the quote.
- A new `QuoteLineItem` dataclass holds one frozen, numbers-only row: `part_number`, `revision`,
  `quantity`, `markup_percent_applied`, `price_each`, `extended_price`. `Quote.line_items` is the
  quote's actual content - what ends up on the customer-facing document (future work) - and is
  independent of whatever part happens to be staged at any given moment.
- A new **Quantity** field below the tier table lets the user type *any* quantity for the staged
  part, not just a value matching an existing tier. `Quote.markup_percent_for_quantity(quantity)`
  resolves the markup as a step function: the highest-quantity tier at or below the entered
  quantity, clamping to the lowest tier's markup below the whole range and the highest tier's
  markup above it. No interpolation between tiers - confirmed with the user as the simplest and
  most predictable option, since tier markups are already discrete, hand-chosen breakpoints.
- `Quote.price_line_item(quantity)` previews `(markup_percent, price_each, extended_price)` by
  building a throwaway `QuantityTier` at that quantity/resolved markup and calling the existing
  `price_each()` - so Service-operation floor pricing (ADR 0011) and $0.50 rounding apply
  identically to a typed quantity as to a preset tier.
- **Add to Quote** calls `Quote.add_line_item(quantity)`, which freezes the preview's numbers
  into a new `QuoteLineItem` appended to `line_items`. Once added, a line item's numbers never
  recalculate - not from a later-changed staged part, not from edited rates, not from edited
  quantity tiers - matching how a real quote document is a frozen record, not a live view. The
  same part can be staged and added more than once at different quantities, producing multiple
  independent lines for the same part number (the Sampleton "Qty 4 & 8" case).
- A new **Quote Lines** panel (full-width, below the Part Build / Quantity & Pricing row) lists
  every added line item with a Remove button and a running Total.
- Quote persistence gains a `quote_line_items` child table mirroring the existing
  `quote_quantity_tiers`/`quote_service_operations` pattern (`id`, `quote_id`, `position`,
  `part_number`, `revision`, `quantity`, `markup_percent_applied`, `price_each`,
  `extended_price`), and the `quote_builder` schema migration version is bumped to 4.

## Consequences

- A single `Quote` record can now represent an entire customer RFQ response: multiple parts,
  each at one or more quantities, as a flat list of independently-priced, frozen lines.
- The staged Part Build / Quantity & Pricing panels are reusable scratch space: loading a
  different part build to add its lines does not alter or remove previously-added line items for
  other parts.
- Printable/exportable quote document generation (matching the business's letterhead quote
  layout) is explicitly out of scope for this change and remains a future task; `Quote Lines` is
  the underlying data that output would eventually be built from.
- Legacy quotes saved before this change simply load with an empty `line_items` list; their
  existing single-part/quantity-tier data is unaffected and still loads and saves correctly.
