# ADR 0001: Consolidate modules under Open_ERP_v001

**Status:** Accepted
**Date:** 2026-09-30

## Context

The QMS system started as two independently-created folders side by side in the synced
`CUSTOM SOFTWARE` folder: `INSPECTION FRONT END` (a Tkinter part-inspection app) and
`METROLOGY DATABASE` (an inspection-tool inventory + calibration tracker). More QMS modules are
planned. The two existing projects had inconsistent layouts:

- `INSPECTION FRONT END` had no `pyproject.toml` (not installable), a top-level script entry point
  that used absolute `gui.*`/`modules.*` imports, no `tests/`, and build/scratch artifacts
  (`.venv`, `build/`, `dist/`, a `.zip`) committed alongside source.
- `METROLOGY DATABASE` already had a `pyproject.toml`, `tests/`, and `scripts/`, but used a flat
  (non-`src/`) package layout and mixed two related-but-distinct packages
  (`inspection_tools`, `metrology_app`) under one project name that didn't describe either.
- Neither project shared code with the other despite clear overlap (SQLite/Excel storage,
  "next to the app" config resolution, PDF/report generation, part/tool lookups).
- The team works from two physical locations and wants to keep using Google Drive sync rather
  than adopt git for this project.

## Decision

Create `Open_ERP_v001/` as the umbrella workspace, still inside the synced folder, with:

- `packages/<module-name>/` — one folder per application, each with its own `pyproject.toml` and
  `src/<package>/` layout, installable independently via `pip install -e .`.
- `packages/_module_template/` — a scaffold to copy when starting the next module.
- `libs/qms_common/` — an empty package reserved for logic shared across modules, populated only
  once real overlap needs it (not a speculative extraction as part of this move).
- `data/` — a place for real business records that had ended up inside a module's source tree
  (see `legacy_part_sandbox`), separate from source and from module-local scratch data.
- `docs/adr/` — this decision log, since there's no git history to record *why* changes were made.

Both existing modules were copied (not moved) into this layout; the original
`INSPECTION FRONT END` and `METROLOGY DATABASE` folders were left in place pending review.

## Consequences

- Both modules can now be installed/run the same way (`pip install -e .` + a console script).
- Adding a third module means copying `_module_template/`, not inventing a new layout.
- `INSPECTION FRONT END`'s absolute `gui.*`/`modules.*` imports were rewritten to relative imports
  so the code works nested one level deeper under `src/inspection_front_end/`.
- `METROLOGY DATABASE`'s `app_paths.get_app_root()` was updated to walk up one additional parent
  directory, since `inspection_tools` now lives under `src/` instead of directly under the
  package root.
- No git repository was introduced; Google Drive sync remains the mechanism for working across
  two locations. See the root `README.md` for the sync ground rules this implies.
