# ADR 0006: Value-add costing and quote markup

**Status:** Accepted
**Date:** 2026-10-01

## Context

The legacy Quote Sheet distinguishes value-add services from purchased or subcontracted
charges. The Info Tables sheet has a per-operation Value Add flag and a separate Service
Markup. Quote quantity markups are intended to apply to the value created by in-house work,
not to materials or other already-priced charges.

For example, a part with $2.70 of value-add work and $6.946 of purchased-component charges at
the component's 15% service markup should use the quote's quantity markup on $2.70, then add
$6.946. Applying the quantity markup to the full $9.646 build cost would markup the component
charge a second time.

## Decision

- Each operation-rate row has a persisted `value_add` classification, corresponding to the
  legacy workbook's Value Add Y/N column. Core in-house services such as Mill, Turn, and Hand
  Work are value-add; purchase, finishing, amortization, and outsource types default to
  non-value-add.
- Part Builder reports the cost in two portions: value-add operation cost and other charges.
  Non-value-add operation charges use their operation type's Service Markup. Purchased-component
  expenses use the Purchase Component Service Markup. Flat expense amounts remain as-entered.
- Quote Builder applies the selected quantity-tier markup only to value-add cost, adds other
  charges, then rounds the resulting sell price upward to the next $0.50.
- Quotes snapshot both cost portions. The total `part_cost_snapshot` remains for compatibility
  and display. Older saved quotes have no breakdown; they continue to treat the old total
  snapshot as value-add so their existing pricing behavior is preserved.
- Existing operation-rate databases gain the `value_add` column without dropping user data.
  Known built-in operation types are migrated to their workbook classification, including when
  restoring older JSON exports; new operation types are classified when created.

## Consequences and deferred work

- Changing an operation's Value Add classification changes how newly loaded part builds are
  priced; saved quotes retain their cost snapshots.
- Minimum charges are job-level amounts and must be allocated across quote quantities. They
  remain stored but are not yet included in the per-part total.
- Flat expense lines are treated as already-priced charges; use purchased-component mode when
  package allocation and the Purchase Component Service Markup should be calculated.
