# 0019: Builder pricing standards and linked blanket releases

Status: Accepted

## Context

Quote prices need explicit per-line exceptions without destroying calculated cost history.
Blanket commitments must be distinguishable from production releases, with automatic remaining
quantities. Repeated operation entry needs reusable time/charge defaults and keyboard navigation.

## Decision

- A Quote Line keeps its original frozen calculated Price Each and an override flag. Override
  changes the final price and extension only; Restore returns to the frozen baseline. Older
  lines capture their saved price on first override. Saved invoice prices remain independent.
- PO Order Type is Standard, Blanket or Release, separate from production status. A Release
  stores its parent Blanket UUID. Customers and normalized part/revision must match. All linked
  release quantities, including closed history, consume capacity. Saves use an immediate write
  transaction to validate capacity and prevent invalid parent edits or concurrent over-release.
- Explicit Blanket quantities are total commitments. Existing manual BLANKET rows are remaining
  balances and are not inferred or converted automatically. Ambiguous legacy conversions are
  rejected. Jobs, delivery and invoices belong to Standard/Release orders, never commitments.
- Schedule reports remaining commitment; Finance and Crystal Ball exclude explicit commitments
  from released-order revenue/history. Finance source details identify a release's parent.
- Value-add operations store standard minutes and standard line charge. Use Standard copies
  both into an editable step; time cost and line charge are additive. Changing a standard does
  not mutate saved steps. Operation rates store a position used by both the management table
  and step picker. Move Up/Move Down saves a custom sequence immediately, across classifications.
  Older records without positions initialize value-add first; subsequent loads never re-sort a
  saved sequence. New operations append and edits retain their position. Existing part steps
  are not rearranged.
- Shared combobox navigation supports editable prefix completion and readonly initial-letter
  cycling, including native dropdown lists. Walk-in names remain valid editable input.

## Persistence and recovery

Quote schema 6, PO schema 3 and migrated operation-rate columns preserve older records using
defaults. Operation positions round-trip in SQLite exports and JSON list order; older exports
without positions receive the initial value-add-first sequence. The parent self-reference is
deferred so recovery accepts exports in arbitrary row
order. Quote recovery includes lines, tiers, service snapshots and settings as well as headers.
No live records are migrated during implementation or testing.
