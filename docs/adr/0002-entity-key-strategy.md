# ADR 0002: Standardize on UUID internal keys + human-facing display keys

**Status:** Accepted
**Date:** 2026-10-03

## Context

With the module map for the full suite settled (10 modules: Inspection, Metrology, Part Builder,
Quote Builder, Customer Registry, Master Schedule, Job Traveler, Crystal Ball, Expense Tracker,
Finance), those modules need a consistent way to reference each other's records - e.g. a Job
needs to reference its Part and Customer, Crystal Ball needs to aggregate history by Part, and
Finance needs to roll up Master Schedule and Expense Tracker data by the same entities.

Two problems needed solving at once:

1. **Data quality of human-entered identifiers.** The existing Excel templates already show real
   part numbers recorded inconsistently - `'SMT520311-B'` vs `'SMT520311 '` (trailing space) in
   `2026 MASTER SCHEDULE.xlsx`. Using these raw strings as join keys between modules would
   silently create duplicate "parts" or fail to link records together.
2. **Concurrent record creation across two synced locations.** This workspace is edited from two
   physical locations via Google Drive sync, not a client-server database. An auto-increment
   integer primary key (e.g. `id = 47`) can be independently assigned to two different records
   created offline on different machines at the same time; the collision only surfaces later,
   silently, once the files sync.

This mirrors a pattern already in production in `metrology-database`: `InspectionTool` uses a
UUID as its real primary key and a separate, human-editable "Asset Tag" for display/search.

## Decision

Every core entity across every module (Part, Customer, Quote, Job, Expense line, etc.) gets:

- An **internal key** — `<entity>_id`, a UUID, generated client-side (`uuid.uuid4()`) at record
  creation time. This is what foreign keys between modules and tables reference. It is never
  shown in ordinary UI and never user-editable.
- A **display key** — the human-entered/human-readable identifier already in use today (Part
  Number + Revision, Job/PO #, Quote #, Customer Name). This is what people type, scan, search
  by, and see in the UI, on printed travelers/barcodes, and in exports. It has its own uniqueness
  rule and is normalized (trimmed, uppercased) before that uniqueness check runs or it's used to
  look up an existing record.

This is documented in full, with an example entity diagram, in
[libs/qms_common/ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md). Two small shared helpers
(`new_entity_id()`, `normalize_display_key()`) were added to `qms_common.entity_ids` so every
module implements this identically rather than each reinventing it.

UUIDs were chosen over auto-increment integers specifically because of the two-location sync
workflow: UUIDs generated independently on two machines are effectively guaranteed not to
collide, so records can be created offline/concurrently without a coordinating server.

## Consequences

- Every new module's schema (SQLite tables, Excel-backed models, whatever the module uses)
  should define its primary key as a UUID `TEXT` column and its display key as a separate,
  normalized, uniquely-constrained column - not the other way around.
- Cross-module lookups resolve a display key to its `<entity>_id` once (e.g. Quote Builder
  looking up a Part by Part Number+Rev) and store the resulting UUID as the foreign key, rather
  than re-resolving by display key on every read.
- Blanket orders (parent/child jobs) become a real `blanket_parent_job_id` self-reference on
  `Job`, replacing the `SUMIFS`-by-part-number-and-status pattern used in the current Master
  Schedule spreadsheet.
- This does not change `inspection-front-end` or `metrology-database`'s existing schemas
  retroactively; `metrology-database`'s `InspectionTool` already follows this pattern and is the
  precedent the rest of the suite is now standardizing on.
