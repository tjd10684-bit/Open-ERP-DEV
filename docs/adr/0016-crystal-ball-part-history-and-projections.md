# ADR 0016: Crystal Ball - part history and projections

**Status:** Accepted
**Date:** 2026-10-02

## Context

Crystal Ball replaces the `Crystal Ball Part Projections MK7_0.xlsx` workbook: one row per part
(per customer sheet) with a quantity per year back to 2017, a 3-year average, YTD delta, a
hand-counted stock figure, WIP, earnings/average price and hand-built Top 20 ranking sheets. The
workbook is maintained by hand and has drifted (stale average formulas, `#DIV/0!` cells,
inconsistent customer/treatment spellings, cell colors used as part families).

## Decision

- **A part is customer + part # + revision**, matched case-insensitively and ignoring
  surrounding spaces. Parts are the union of PO Builder lines and Crystal Ball's own records.
- **A part counts as soon as its PO comes in.** A year's quantity is the sum of PO Builder line
  quantities whose PO `date_received` (else `created_at`) falls in that year - not invoiced
  quantity. Closed lines (ADR 0015) **are still counted**: closing a paid line hides it from
  working views, but must not erase it from sales history.
- **Revenue** per order = quantity x the latest invoice price for that line, else the
  exact-quantity quote price, else unknown (contributes nothing).
- **Pre-system years live in `crystal_ball_history`** (one row per part per year: quantity and
  optional revenue), entered by hand or by the later workbook import. History is **added** to
  PO quantities for the same year, so a year must not be in both.
- **`crystal_ball_parts`** stores what the system can't derive: treatment, the hand-entered
  stock count (and the date it was counted - stamped automatically), and notes.
- **Projections stay simple:** 3-year average = mean of the three full years before the chosen
  year (missing years count as 0); pace = YTD / fraction of the year elapsed (current year only);
  delta = pace - average; short = average - ordered this year - stock (floored at 0); active =
  anything ordered in the chosen year or the 3 before it. Typical order / interval / next
  expected come from the last 6 PO Builder orders (medians).
- **Rankings** are computed (competition ranking: ties share a rank) by quantity or revenue for
  any year and customer, with last year's rank for movement - replacing the hand-built sheets.
- **Dropped:** WIP (the shop no longer stores WIP) and part-family colors.
- **Loading prior years:** `CrystalBallStore.import_parts` writes history for years before the current
  one, from an outside one-time importer that is not part of this repository. The current year and
  later are never imported, because those counts come from real POs.
  - Re-running an import is safe: it overwrites treatment, stock and the listed years and keeps notes.
  - The import is all-or-nothing and takes a recovery snapshot first.

## Consequences

- Crystal Ball never writes PO, invoice or quote data; its two tables are keyed by
  customer/part/revision, so history exists even for parts PO Builder has never seen.
- Entering a year in history that also has PO Builder orders double-counts it; the Edit History
  dialog shows both columns side by side to make that visible.
- Both tables are included in recovery snapshots and JSON restore.
- Imported Sampleton revisions (e.g. `SMT520310` rev `C/C`, or plain `SMT410120` with no rev) are separate parts from PO Builder entries with a different revision (`SMT410120` rev `0`). Keep PO revisions consistent with the imported ones, or fix them with Edit Part Info / Edit History.
