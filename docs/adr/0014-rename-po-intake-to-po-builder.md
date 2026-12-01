# ADR 0014: Rename PO Intake to PO Builder

**Status:** Accepted
**Date:** 2026-10-07

## Context

Before starting real feature work on the PO Intake module, the user asked to rename it to
**PO Builder** to keep the naming convention consistent with the suite's other active modules -
Part Builder and Quote Builder both end in "Builder," while PO Intake was the only Job Pipeline
module named after an action ("intake") instead of that pattern.

## Decision

- Renamed the module, throughout the codebase, from **PO Intake** to **PO Builder**: package
  folder `packages/po-intake` -> `packages/po-builder`, Python package `po_intake` ->
  `po_builder`, console script `po-intake` -> `po-builder`, sidebar `module_id` `po_intake` ->
  `po_builder` (matching the `part_builder`/`quote_builder` id convention), and every doc/config
  reference: root README (layout diagram, Job Pipeline prose, placeholder-package list, and the
  "only place a Job is created" callout), `ENTITY_KEYS.md`'s entity diagram and prose,
  `.vscode/settings.json`, `Open_ERP_v001.code-workspace`, and
  [master-front-end's README](../../packages/master-front-end/README.md) and
  `module_registry.py` (including the prose mentions of PO Intake inside Master Schedule's and
  Customer Registry's own descriptions).
- PO Builder was still a true placeholder (just a `print()` stub) at the time of this rename, so
  there was no GUI code or persisted data to migrate - this was a pure naming change.

## Consequences

- ADRs 0003 and 0005, written before this rename, still refer to the module as `po-intake`/
  "PO Intake" - left as-is, since ADRs are a point-in-time historical record, not living
  documentation. This ADR is the pointer for anyone confused by that older name while reading
  history. (ADR 0003's filename itself,
  `0003-po-intake-invoicing-and-sidebar-grouping.md`, is also left unchanged for the same
  reason.)
- Anyone with an existing local checkout must re-run `pip install -e .\packages\po-builder` (the
  old `po-intake` editable install will 404 - the folder no longer exists at that path) after
  pulling this change.
