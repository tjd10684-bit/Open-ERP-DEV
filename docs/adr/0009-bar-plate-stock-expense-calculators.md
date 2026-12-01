# ADR 0009: Bar Stock and Plate Stock expense calculators

**Status:** Accepted
**Date:** 2026-10-02

## Context

The original workbook's "QUICK TOOLS" section let a user derive a part's material cost from
raw-stock purchasing data without leaving the sheet: Parts Per Bar / Parts Per Plate calculators
turn stock and part dimensions into a parts-per-container count, and Purchase Bar Stock /
Purchase Plate Stock blocks divide the container's purchase cost by that count to get a per-part
cost. Additional Expenses previously only supported a flat cost or a purchased-component
(package) calculation, so a user costing a part cut from a bar or plate had to do this division
outside the program and type in the result - defeating the point of keeping the data
user-readable and the costing auditable inside the app.

## Decision

- `ExpenseLine` gains a third cost-derivation mode, "container stock" (`is_container_stock`,
  true when `parts_per_container > 0`), alongside the existing flat and purchased-component
  modes. Its raw cost is `cost_per_container / parts_per_container`.
- Bar stock and plate stock share the same `parts_per_container` / `cost_per_container` fields
  and markup behavior; `stock_kind` (`"bar"` or `"plate"`) only selects which quick calculator
  the dialog shows, since the underlying math is identical for both.
- Bar/plate stock is marked up by the **Purchase Stock** Op Type's Service Markup (the same
  pattern as purchased components using the **Purchase Component** Op Type), consistent with
  both being a vendor's material being resold rather than shop labor.
- The dialog's quick calculators (Parts Per Bar: bar length / cut length; Parts Per Plate:
  `floor(plate X / part X) * floor(plate Y / part Y)`) only fill the Parts Per Bar/Plate field
  when their "Calculate" button is pressed. The field stays editable afterward so a later
  typed-in override is never silently clobbered by re-editing the calculator's raw inputs.
  The calculator's own raw inputs (bar length/cut length, or part/plate dimensions) are
  persisted alongside the result so the dialog can be reopened and re-derived.
- The Additional Expenses dialog's purchased-component checkbox becomes a four-way mode
  selector (Flat / Purchased Component / Bar Stock / Plate Stock); only one mode's fields are
  saved per expense line, matching the existing flat-vs-purchased-component mutual exclusivity.
- Existing JSON and SQLite records remain readable. SQLite receives the new container-stock and
  quick-calculator-input columns through the Part Builder schema migration (version 4); missing
  columns default to 0/empty, which keeps older expenses flat-cost.

## Consequences

- A user can cost a bar- or plate-stock part entirely inside Part Builder, with no external
  spreadsheet math, matching the project's goal of keeping all costing logic and its inputs
  visible and auditable in the application (and in the underlying human-readable database).
- Bar stock and plate stock are functionally one calculation differentiated only by which
  quick-calculator inputs produced `parts_per_container`; there is no duplicate persistence or
  markup logic to keep in sync between them.
- Existing purchased-component and flat-cost expenses, and their markup/basis-text display,
  are unaffected.
