# ADR 0017: Actual expense purchases and consistent filtered reporting

Date: 2026-10-02

Status: Accepted

## Context

The legacy expense workbook repeats supplier, date and purchase reference on every item,
including separate Tax and Shipping lines. Purchases mix materials, tooling and overhead.
Some entries have unit quantities; others are simple flat amounts. Its extended-price formulas
contain cross-row references, so historical amounts require reconciliation before import.

The user approved a purchase-oriented entry tab and a spending overview, explicitly deferring
all data import until the working module has been verified.

## Decision

- Expense Tracker records actual purchase costs, independently of estimated Part/Quote Builder
  costs. It is neither an accounts-payable system nor an inventory or payroll processor.
- A purchase has supplier/payee, expense date, optional supplier reference and notes, ordered
  item lines, and optional actual Tax/Shipping charges. Supplier references are not customer POs.
- Suppliers and categories use UUID relationships. Seed reference names/definitions only.
  Renaming and inactivation preserve history; Tax and Shipping are protected categories.
- Items use Per Unit or Flat Amount pricing. Decimal arithmetic rounds extensions half-up to
  cents; quantities and prices persist as decimal text. Positive fractional quantities are
  permitted. Negative amounts/refunds remain outside the initial scope.
- Save writes the header and items in one transaction. Edits/reordering preserve item IDs.
  Duplicate generates new IDs and clears the reference. Duplicate references warn but do not
  block legitimate split invoices.
- Filtered line rows, including Tax/Shipping charges, are the common source for overview totals,
  monthly bars, category/supplier summaries, the purchase register and CSV exports.
  The register distinguishes matching amount from whole purchase total; selected-purchase
  details explicitly show all lines, including those outside the filter.
- Every new expense table participates in readable recovery exports and relational restore.
  Restore replaces seeded reference rows with exported UUIDs, and rejects missing expense tables.
- Extract the existing Invoice Builder calendar into `qms_common.date_picker`; its old
  `_DatePicker` name remains an import alias for existing callers. Expense Tracker reuses the
  shared picker without depending on Invoice Builder.

## Consequences

Entry avoids repeating purchase headers and supports both supplier receipts and simple shop
expenses. Reports cannot accidentally count whole mixed-category purchases as category totals.
Data remains inspectable and recoverable outside the GUI. No live workbook or historical
expenses are changed; a preview-and-reconcile importer is a separate later task.

## Follow-up: approved review import

After verifying the module, the user approved importing into a separate database copy first,
using same-row quantity/price calculations and explicit Tax/Shipping labels rather than the
workbook's incorrect extensions and conflicting categories.

The importer (a one-time shop migration kept outside this repository) preserves row-level reconciliation in JSON and source row references in purchase
notes, groups by supplier/date/reference, treats blank-reference entries separately, and uses
an all-or-nothing business-data transaction after a recovery snapshot. Unknown/invalid records
and existing purchase conflicts block import. The live database remains unchanged pending
review of the copy.

## Follow-up: supplier credits (2026-10-27)

Supplier credits use the existing purchase/header/item model with an explicit immutable
record kind, positive stored magnitudes and negative reporting amounts. Older expenses
default to Expense. This preserves decimal validation, category breakdowns, receipt
filing, source navigation and one consistent expense dataset without allowing arbitrary
negative purchases.

Optional same-supplier allocations distinguish original-cost references from dated
noncash applications. Only applications consume settlement capacity. Applications plus
bank matches cannot exceed credit or target purchase capacity; writes are serialized.
Reporting reduces costs at credit issue, not again at application/refund. Bank refunds
are Expense allocations with negative cash cost, never sales/Other Income. Bank-net
offsets and explicit noncash applications are alternative settlement methods, not
additive uses of a credit. Stale source fingerprints remain visibly excluded from cash
reporting; default-kind migration preserves existing normal expense fingerprints.

Credit allocations participate in SQLite/JSON recovery, including old no-credit
snapshots. Credit records with missing allocation exports or invalid settlement
relationships are rejected. No existing shop refunds are converted without approval.
