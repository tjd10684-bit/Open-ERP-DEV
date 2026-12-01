# ADR 0003: Add PO Intake + Invoicing modules; group the sidebar into four sections

**Status:** Accepted; the "only place a `Job` is created" decision is superseded in part (see note)
**Date:** 2026-10-10

> Superseded in part: PO Builder (formerly PO Intake, [ADR 0014](0014-rename-po-intake-to-po-builder.md))
> records only the `PurchaseOrder` and its line items; it has no `Job` or `quote_id` concept. Job
> Builder (the Job Traveler module) creates the `Job` and its traveler from a PO line when the user
> saves a reviewed traveler, and each `Job` links back to its PO line. The rest of this ADR (the
> Invoicing module and the four sidebar groups) still stands. See
> [ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md).

## Context

With the master front end's sidebar built and all 10 originally-planned modules scaffolded, two
gaps in the current Excel-based workflow surfaced that the module map didn't cover:

1. **No way to record an incoming customer PO.** Today, a new job is added by manually typing a
   new line directly into the `2026 MASTER SCHEDULE.xlsx` sheet. The new system explicitly does
   not want Master Schedule directly editable, so there was no replacement for "a customer PO
   comes in, someone enters it, a job now exists."
2. **No invoicing tab.** Once a job's parts are complete, there is currently no way to combine
   that job's line items (Part #, Qty, Price) into a customer-facing Invoice. The existing
   `TD MANUFACTURING INVOICE BLANK.xlsx` template (now in `TEMPLATE FILES/`) shows this is really
   one shared set of line items reused across three views on one sheet: an **Invoice** (header +
   Bill To, sourced from Customer Registry + line items + total), a **Packing Slip** (same
   header/lines, but "Qty Shipped" vs. "Qty Ordered" to support partial shipments), and a
   **Signature Page** (line items again + a Received By/Date signature block).

Separately, the sidebar had grown to 10 flat, unsorted entries with no visual structure, and the
user identified a natural way to think about them: some are steps every job passes through
("process tabs" - Part Builder, Quote Builder, Job Traveler, Inspection Front End), some are
interactive views over jobs already in progress rather than steps ("reports" - Master Schedule,
Crystal Ball), and Finance/Customer Registry/Expense Tracker are shared reference/money data
that cuts across every job rather than belonging to one.

## Decision

**Two new modules, both placeholders for now:**

- **PO Intake** — records an incoming customer PO and is the *only* place a `Job` record is
  created (linked to its `part_id`, `customer_id`, and optionally the originating `quote_id`).
  Master Schedule becomes purely read/report-only over jobs that already exist; it never creates
  or directly edits them.
- **Invoicing** — pulls a completed job's line items and produces its Invoice, Packing Slip, and
  Signature Page as one record's three printed views (matching the shape of
  `TD MANUFACTURING INVOICE BLANK.xlsx`), not three separate entities. This is the last step in a
  job's lifecycle, closing it out.

**Sidebar is grouped into four sections** (see `GROUPS` in
[module_registry.py](../../packages/master-front-end/src/master_front_end/module_registry.py)),
rendered as labeled headers over each section's modules rather than one flat list:

- **Job Pipeline** — Part Builder, Quote Builder, PO Intake, Job Traveler, Inspection Front End,
  Invoicing, in process order. Every step that touches a specific job, start to finish.
- **Planning & Reports** — Master Schedule, Crystal Ball. Interactive views over jobs already in
  the pipeline; not where jobs are created or edited.
- **Business Operations** — Customer Registry, Expense Tracker, Finance. Shared reference data
  and money that cuts across every job, rather than belonging to one job's process.
- **Quality & Tooling** — Metrology Database. Standalone compliance system, unrelated to the job
  pipeline.

Master Schedule stays in Planning & Reports (not Job Pipeline) even though it's tightly coupled
to jobs, because - now that PO Intake owns job creation - Master Schedule's role is purely to
report/track status, the same as Crystal Ball.

## Consequences

- `ModuleEntry` gained a `group: str` field; `shell.py`'s sidebar now renders non-selectable
  group-header rows interspersed with module rows (a `Listbox` with a parallel
  `_row_module_ids` list mapping each row to a module ID or `None` for headers/spacers), instead
  of one flat list mapped 1:1 to `MODULES`.
- The suite is now 12 modules instead of 10. [ENTITY_KEYS.md](../../libs/qms_common/ENTITY_KEYS.md)'s
  example entity diagram was updated: `Job` is now annotated as "created only by PO Intake," and
  a new `Invoice(invoice_id, job_id)` entity was added, referencing `Job` the same way Job
  Traveler/Inspection/Crystal Ball already do.
- PO Intake's relationship to Quote Builder (must every PO trace back to an existing Quote, or
  can some be entered standalone?) is not yet decided - `quote_id` is modeled as optional on
  `Job` for now, pending that discussion.
- Whether Master Schedule needs any editing capability at all (e.g. shop-floor status updates as
  a job moves through production) or is fully read-only is not yet decided.
