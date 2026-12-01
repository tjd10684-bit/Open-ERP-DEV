# ADR 0004: Rename Metrology Database to Metrology Library; add Tooling Library

**Status:** Accepted
**Date:** 2026-09-30

## Context

While reviewing the Quality & Tooling sidebar group (currently just Metrology Database), the user
identified that a **Tooling Library** module will likely be needed too - a catalog of shop tooling
(cutters, fixtures, holders, etc.), parallel to Metrology's inspection-tool inventory, and
referenced by Part Builder's process lists and Job Traveler.

With two modules in this space, "Metrology Database" read as inconsistent next to a
"Tooling Library" name - one names the storage mechanism (a database), the other names the
collection of things being tracked (a library of tooling). The user asked to standardize on
"library" for both.

## Decision

- Renamed the existing module, throughout the codebase, from **Metrology Database** to
  **Metrology Library**: package folder `packages/metrology-database` -> `packages/metrology-library`,
  Python package `metrology_app` -> `metrology_library`, sidebar `module_id`
  `metrology_database` -> `metrology_library`, and every doc/config reference (root README,
  `ENTITY_KEYS.md`, `.vscode/launch.json`, `.vscode/settings.json`,
  `Open_ERP_v001.code-workspace`). The underlying `inspection_tools` package (the actual SQLite
  tool-inventory library `metrology_library` wraps a GUI around) keeps its existing name - it
  isn't "Metrology"-branded, it's the general-purpose inspection-tool inventory engine, and
  renaming it was out of scope for this naming pass.
  - The one place "database" language is intentionally kept: UI text and dialogs that refer to
    the actual SQLite database *file* the user is connecting to (e.g. "Choose Metrology
    Database", the `metrology` console script, the `MetrologyApplication` class, the app's own
    title bar "Metrology - <file>.db"). Those correctly describe a database file, not the module.
- Added a new placeholder module, **Tooling Library**, in the same Quality & Tooling sidebar
  group as Metrology Library. Scaffolded from `_module_template` like the other placeholders,
  with no real logic yet - its schema (e.g. does it share `inspection_tools`'s
  `InspectionTool`-style pattern, or need its own model) is deliberately left open until it's
  actually built.

## Consequences

- ADRs 0001-0003, written before this rename, still refer to the module as `metrology-database`/
  "Metrology Database" - left as-is, since ADRs are a point-in-time historical record, not living
  documentation. This ADR is the pointer for anyone confused by that older name while reading
  history.
- The suite is now 13 modules. Root README's module list, layout diagram, and
  [master-front-end's README](../../packages/master-front-end/README.md) were all updated to
  reflect both the rename and the new module.
- Anyone with an existing local checkout must re-run
  `pip install -e .\packages\metrology-library` (the old `metrology-database` editable install
  will 404 - the folder no longer exists at that path) after pulling this change.
