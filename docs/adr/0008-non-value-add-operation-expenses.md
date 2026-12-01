# ADR 0008: Non-value-add operations appear as Additional Expenses

**Status:** Superseded in part by [ADR 0010](0010-standardized-non-value-add-expense-editing.md)
**Date:** 2026-10-01

> Superseded: Purchase Stock is no longer excluded from linked expenses, and linked expenses are
> no longer read-only - see ADR 0010 for the current behavior. The rest of this ADR (linking by
> operation UUID, name/position sync, no double counting) remains accurate.

## Context

Non-value-add operation charges are costs passed through to the customer rather than work that
receives Quote Builder's quantity-tier markup. Showing those charges directly in Additional
Expenses gives users one place to review all non-value-add costs and avoids presenting them as
value-add labor.

## Decision

- Each non-value-add operation automatically has a linked Additional Expense named
  `Op# - Op Type`, where the number is its position in the ordered build steps.
- The generated expense mirrors the operation's current calculated per-part cost, including its
  Operation Rate Service Markup. Its cost is a flat amount, so it is not marked up a second time.
- The generated expense is linked by the operation UUID. Its name and cost update when the
  operation is edited, reordered, reclassified, or removed. It is read-only in the expense
  editor; edit or remove its source operation instead.
- A linked operation charge contributes to cost through its Additional Expense only, never
  through both the operation subtotal and the expense subtotal.
- Purchase Stock remains a zero-cost process signal and is excluded from generated linked
  expenses. Its stock cost is still entered separately as a user-managed flat or
  purchased-component expense.
- Existing JSON and SQLite records remain readable. SQLite receives a nullable operation-link
  column through the Part Builder schema migration.

## Consequences

- The expense list is the complete view of non-value-add operation charges and other
  part-specific expenses.
- Moving a step changes its generated `Op#` name while preserving its operation link.
- Existing non-value-add operation pricing and purchased-component markup behavior remain
  unchanged; quote quantity markup continues to apply only to value-add operation costs.
