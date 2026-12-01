# ADR 0007: Purchase Stock expense requirement

**Status:** Superseded by [ADR 0010](0010-standardized-non-value-add-expense-editing.md)
**Date:** 2026-10-01

> Superseded: Purchase Stock now auto-generates a linked Additional Expense like every other
> non-value-add operation, so this requirement is no longer enforced; see ADR 0010.

## Context

Purchase Stock is a non-value-add step that signals the process sequence, while its per-part
cost is calculated or entered in the separate Additional Expenses list. The ordered step must
not create a second cost from operation time or a line charge.

## Decision

- A Purchase Stock build step has no time or line-charge input. Its ordered step row is
  informational and directs users to Additional Expenses.
- The stock cost remains a user-managed Additional Expense entry, not linked to the
  zero-cost Purchase Stock process signal. It can be entered as a flat per-part amount or
  calculated from purchased-component package quantities and package cost.
- At least one Additional Expense row of any kind is required to save a part build containing a
  Purchase Stock step. This requirement does not create a link between stock expenses and
  Purchase Stock steps; users can have multiple expenses and purchase-stock steps. Automatic
  expense rows for other non-value-add operations are covered separately by
  [ADR 0008](0008-non-value-add-operation-expenses.md).
- The same validation is enforced in the PartBuild model and persistence save boundary, not
  only in the GUI.

## Consequences

- A build with a Purchase Stock step and no expense rows cannot be saved.
- Removing the last expense from such a build restores the missing-expense warning and prevents
  saving until an expense is added or the Purchase Stock step is removed.
- Flat expenses remain as-entered; purchased-component expenses use the configured Purchase
  Component service markup.
