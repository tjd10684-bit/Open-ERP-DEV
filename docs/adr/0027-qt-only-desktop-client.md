# ADR 0027: Qt is the only desktop client; Tk is frozen, then removed

**Status:** Accepted
**Date:** 2026-12-21
**Builds on:** ADR 0025 ("Rules live outside the screens")

## Context

Open ERP has two desktop clients: the Tk client in the shop and the Qt client (0.4.0 early-access
pilot). Running both doubles the work: features and fixes are often built twice, and about 60% of
the test functions (1,817 of 2,967 on 2026-12-21) exercise Tk screens. A full suite takes about
20 minutes, and most of the flaky failures come from Tk-era shared state.

The Qt client is not yet independent of Tk. Starting it loads 25 modules that import tkinter.
Even the API client (`erp_api.client`) loads Tk, because it borrows a small helper from
`qms_common.session`, which also holds Tk session code. Many Qt screens reuse logic from the Tk
application package (`master_front_end`) for the same reason: business rules and Tk screen code
share a file.

Planned phone and browser clients (ADR 0025) will not run this Python code; they see only the
HTTP API. Business rules therefore need to live in plain modules that the API calls, not in
either toolkit.

Today one person uses Open ERP with a SQLite workspace on two PCs, never at the same time.
SQLite for single-user and PostgreSQL for multi-user workspaces both stay (ADRs 0023 and 0025).

## Decision

- **Qt is the desktop client going forward.** Tk is frozen: bug fixes only, no new features.
- **Toolkit-neutral core.** Code that the API or Qt imports must not import tkinter. Mixed
  modules are split into a plain logic module and a screen module; Tk keeps working by importing
  the logic from its new place. A guard test enforces the rule once the split is complete.
- **Order of work:**
  1. Make `erp_api` and `master_qt` import without Tk; Qt stops importing `master_front_end`.
  2. Close the gaps that block retiring Tk: draft-safety checks for local timeout, a
     toolkit-neutral settings hook for in-process measurement accessories (in-process
     accessories still receive a Tk parent; out-of-process measurement modules already work in
     Qt), a packaged self-test that checks Qt, gauge capture on real hardware, and a guided tour
     built from Qt screens.
  3. A one-week shop trial of Qt on both PCs, with the 0.3.x Tk installer kept as a fallback.
  4. Remove the Tk screens, their tests, the standalone Metrology and Inspection launchers, and
     Tk/Tcl from the installer.
  5. Redesign testing around a parallel test set with a record of run times and failures.
- **Not blocking removal:** the assistant's Qt screen hooks (cutover checklist item 15),
  PostgreSQL workspaces in the chooser and private-server account administration. Neither
  client has the last two; they continue under ADRs 0023 and 0025.

## Consequences

- Tk users get fixes only until removal; new behaviour goes into neutral modules and Qt.
- Step 1 moves code between modules without changing behaviour; the existing tests confirm it.
- Removing Tk removes most of the screen tests and shortens full runs. Tk-specific conventions
  (Tk variables, `bind_within`, `SaveButton`, `ColumnLayout`) leave HANDOFF at step 4.
- In-process measurement accessories need a new settings contract version; the Module SDK and
  the U-WAVE module are checked before it changes.
- Standalone Metrology and Inspection launchers are not carried over.
