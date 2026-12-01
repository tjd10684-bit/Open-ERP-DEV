# ADR 0011: "Service" Op Type classification with quantity-dependent minimum-charge pricing

**Status:** Accepted
**Date:** 2026-10-03

## Context

Some non-value-add operations are outside services billed by the vendor with a job-level
minimum charge (e.g. "Finish - Black Ox" might have a $200 minimum charge regardless of
quantity) and, past a certain quantity, a minimum per-unit cost floor below which the vendor
won't go (e.g. $1.00/part). Part Builder's cost model is deliberately quantity-independent (one
flat per-part cost, regardless of how many will ultimately be ordered), so it cannot allocate a
job-level minimum charge across parts - that requires a quote quantity, which only exists in
Quote Builder. `OperationRate.min_charge` already existed in the schema but was unused for
exactly this reason (see the comment removed from `PartBuild`'s per-part cost calculation).

Not every non-value-add operation needs this: Purchase Stock, Purchase Component, and most
finishing operations are priced with a flat markup on a known per-part raw cost, with no
minimum-charge floor. Applying quantity-dependent floor logic to every non-value-add operation
would be unnecessary overhead and would change existing pricing behavior for operations that
were never meant to have it.

## Decision

- `OperationRate` gains two new fields: `min_cost: float` (the lowest per-unit price a Service
  will ever charge, once quantity is high enough that `min_charge` stops being the binding
  constraint) and `is_service: bool` (opts an operation into this behavior).
- The "Value Add?" GUI field becomes a 3-way classification - **Yes** (`value_add=True`),
  **No** (both `False`, today's flat non-value-add markup), or **Service**
  (`is_service=True`, implies non-value-add) - edited through a small custom tri-state chooser
  dialog (`_ask_classification`) since Tkinter has no built-in 3-option prompt. No default
  `DEFAULT_OPERATIONS` entry is auto-reclassified as "Service" (including the Finish-* ops that
  already carry a nonzero `min_charge`); a user must explicitly flip the classification.
- Part Builder treats a Service-classified operation like Purchase Stock: no time or line charge
  (`raw_op_total` returns 0), and it still auto-generates a linked Additional Expense row (see
  [ADR 0010](0010-standardized-non-value-add-expense-editing.md)) showing $0, since its real
  cost is unknowable until a quote quantity exists. The expense's Basis column shows "Priced per
  quantity in Quote Builder" instead of the usual calculator summary for these rows.
- Quote Builder snapshots each Service-classified build step as a `ServiceOperationSnapshot`
  (`op_type`, `min_charge`, `min_cost`, `markup`) when a part build is loaded. Each operation
  line is snapshotted and priced **independently** - multiple lines of the same Service Op Type
  each get their own floor calculation, never pooled into a single shared minimum charge.
- `QuantityTier.price_each` computes, per Service snapshot and at that tier's own quantity `Q`:
  `total_line_cost = max(min_charge, min_cost * Q)`, `unit_price = total_line_cost / Q`, then
  applies that operation's own `markup` (not the tier's quantity-tier markup percent) -
  `unit_price * markup`. The sum of all Service unit prices is added alongside Value Add
  (markup-adjusted) and Other Charges (already marked up) before the existing upward-to-$0.50
  rounding.
- Quote persistence gains a `quote_service_operations` child table mirroring the existing
  `quote_quantity_tiers` pattern (`id`, `quote_id`, `position`, `op_type`, `min_charge`,
  `min_cost`, `markup`), and the `quote_builder` schema migration version is bumped to 3.

## Consequences

- Outside services with a minimum charge/minimum cost floor (e.g. Black Oxide, Anodize runs
  with a per-lot minimum) can now be priced correctly per quantity tier without the user
  calculating the floor allocation by hand outside the program.
- Existing non-value-add operations are unaffected unless a user explicitly reclassifies them as
  "Service" - no default or previously saved operation's pricing behavior changes.
- A Service op's Part Builder-reported cost is always $0 by design; its real contribution to
  price only appears in Quote Builder's per-tier pricing table and markup reference dialog, both
  of which were updated to pass the quote's `service_operations` through to `price_each`.
- The Markup Reference dialog now evaluates each row at the *selected tier's actual quantity*
  (not a fixed reference quantity of 1) so its preview prices match what that tier would really
  charge, including each Service op's floor at that specific quantity.
