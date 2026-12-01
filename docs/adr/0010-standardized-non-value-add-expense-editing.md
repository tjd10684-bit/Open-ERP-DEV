# ADR 0010: Standardized, editable non-value-add expense linking

**Status:** Accepted
**Date:** 2026-10-02

## Context

[ADR 0007](0007-purchase-stock-expense-requirement.md) and
[ADR 0008](0008-non-value-add-operation-expenses.md) special-cased Purchase Stock (excluded
from linked expenses, requiring a separate manual expense and blocking save without one) and
made every linked expense read-only (editable only by changing its source operation's Total
Minutes/Line Charge). In practice this meant Purchase Stock behaved inconsistently with other
non-value-add operations (e.g. Anodize, Purchase Component), and once the
[Bar/Plate Stock expense calculators](0009-bar-plate-stock-expense-calculators.md) were added,
there was no way to actually use them on a linked expense - the editor blocked all changes and
told the user to "edit the operation instead," which doesn't expose any calculator at all.

## Decision

- Every non-value-add operation - including Purchase Stock - automatically has a linked
  Additional Expense row named `Op# - Op Type`, kept in sync by position/type on every refresh.
  There is no special-cased exclusion for Purchase Stock anymore.
- A linked expense's cost (and calculator fields: Flat / Purchased Component / Bar Stock /
  Plate Stock) is seeded only once, from the operation's own calculated cost, at the moment the
  row is first created. After that, `sync_non_value_add_expenses` never overwrites those
  fields - only the row's auto-managed `name` keeps tracking the operation's current position
  and Op Type.
- Linked expenses are fully editable in the Additional Expenses dialog, using the same
  Flat/Purchased Component/Bar Stock/Plate Stock calculators available to manual expenses. The
  dialog keeps the Name field disabled for a linked row (since it's auto-managed) but shows a
  note explaining the link, and every edit of its cost/calculator fields persists across future
  syncs.
- The old requirement that a Purchase Stock build step needs at least one manual Additional
  Expense before saving (`PartBuild.validate_for_save`) is removed - it's standardized like
  every other non-value-add operation and always gets a linked expense through
  `sync_non_value_add_expenses`, which the GUI already calls before every save and refresh.
- Removing a linked expense directly is still blocked ("Remove or change the operation
  instead"); it is recreated by the operation anyway, so removing the source operation (or
  changing its Op Type to a value-add type) is the supported way to make it go away.

## Consequences

- Purchase Stock no longer has special-cased save validation; a part build with a Purchase
  Stock step and no other expenses now saves cleanly, with its cost defined entirely through its
  auto-generated linked expense.
- Users can define a Purchase Stock (or any other non-value-add operation's) actual per-part
  cost directly in Additional Expenses with the Bar Stock/Plate Stock/Purchased Component
  calculators, instead of being redirected to an operation dialog that has no calculator UI.
- Editing a linked expense no longer risks losing its link: the dialog now carries the original
  `entity_id`/`linked_operation_id` through to the saved result instead of creating an
  unlinked duplicate.
- Reordering or renaming operations still updates each linked expense's display name
  automatically; the expense's actual cost is untouched by that resync.
