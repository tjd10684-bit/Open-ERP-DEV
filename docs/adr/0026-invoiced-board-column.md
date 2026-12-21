# ADR 0026: Invoiced board column and board-driven Schedule status (Qt)

**Status:** Accepted
**Date:** 2026-12-20
**Partly supersedes:** ADR 0015's status rules ("job exists -> IN PROCESS; invoiced quantity ->
PARTIAL / DELIVERED") and its manual MAT ORDER / OUTSOURCE / COMPLETE statuses

## Context

The Master Schedule production status is already derived from the Shop Board. A card's
column and finished operations give NEW, IN PROCESS, COMPLETE or DELIVERED. Invoices change only
the billing status (PARTIAL / INVOICED / PAID), and BLANKET is the only manual status left. ADR
0015 still describes the older job- and invoice-driven rules.

The shop runs the board as a Kanban board and wants the Schedule to read the same way. It wants:

- to see a job's board column as its status;
- to move a card by setting its status;
- to see completed jobs from one PO together;
- a separate step between "made" and "delivered" for billing.

## Decision

- **Qt navigation.** Shop Board is a separate module under Planning & Reports, not a Master
  Schedule tab. Both pages use the existing schedule permissions and share the current production
  snapshot and move history. Their filters are independent. Tk keeps the Board tab.
- **Invoiced column.** The board's fixed columns are New, (work centers), Complete, **Invoiced**,
  Delivered. A card can enter Invoiced, like Delivered, only when:
  - its route is finished;
  - it is not a component job;
  - saved invoices linked to its exact PO line cover the full ordered quantity.

  `BoardStore.relocate` rechecks coverage inside the write transaction. Shared code uses the
  constants in `master_schedule.board_model`: `FIXED_STAGES`, `FINISHED_STAGES` and
  `INVOICE_STAGES`. The shared libraries can't import that package, so `qms_common.machines`
  and `part_builder.operation_rates` keep their own copies of the names.
- **Upgrade.** `migrate_board_stages` inserts Invoiced just before Delivered on existing boards.
  Positions are shifted from the end backwards, so the UNIQUE constraint on position holds on
  SQLite and PostgreSQL. If a work center already uses the name, the upgrade stops with an
  error, as the Shipped -> Delivered rename does.
- **Production status is unchanged.** An Invoiced card is still COMPLETE. DELIVERED still means
  the Delivered column, and closing still needs DELIVERED and PAID. Saving or paying an invoice
  never moves a card. Moving to Invoiced or Delivered is always a deliberate board move.
  Qt's Paid column is a derived view of Delivered cards with full, paid invoice coverage; it does
  not add a persisted stage or change the production status. Clearing payment returns the card to
  the Delivered view on refresh.
- **Automatic close from Paid.** A line that has been in the Paid view for 60 days
  (`PAID_AUTO_CLOSE_DAYS`) is closed through the normal line-closure record, so its card leaves the
  board and the Schedule shows CLOSED. The count starts on the latest of the final invoice payment
  date, the card's move to Delivered (its `updated_at`) and the last "Line reopened" board event, so
  reopening restarts it. Full-access Qt users trigger the check when loading or refreshing the
  shared Shop Board or Master Schedule data (`POST /v1/master-schedule/auto-close`, audited on
  servers). It rechecks every line inside
  the write transaction. A background job was not added; a workspace nobody opens closes lines late.
- **Qt Schedule status shows the board column, in the Qt client only.** Tk, the close rules and
  the Production filter keep NEW / IN PROCESS / COMPLETE / DELIVERED. In Qt:
  - the Status column shows the card's column;
  - Cancelled, Cancellation Hold, Closed and Blanket override the column;
  - an out-of-sync traveler is a warning icon with a tooltip, not an "/ OUT OF SYNC" suffix.

  **Set Status...** on a board line works exactly like dropping the card on that column: the same
  rules and Undo. BLANKET / (Automatic) still go through the manual-status API.
- **PO groups.** In Qt, two or more same-PO cards are boxed together within Complete, Invoiced,
  Delivered and Paid. Each PO gets its own color, and the header shows "n of m lines complete".
  Dragging a header from Complete, Invoiced or Delivered moves eligible cards to Invoiced or
  Delivered, one card at a time, with a single Undo. Paid groups are derived and not draggable.
- **Invoice Builder prompt.** Dropping a card or PO without full coverage onto Invoiced leaves it
  in Complete. A popup lists the lines that still need invoices. Its **Open Invoice Builder**
  button opens the PO with the first uncovered line selected when the workspace and user
  permit invoicing. Opening the builder does not create an invoice. After saving, the user
  deliberately moves the card or group again.

## Consequences

- An older client sharing the database sees Invoiced as an ordinary column. It could route
  through it or move cards there without the coverage check. Update every PC together, as with
  any board schema change.
- Report views (finance reconciliation, ready-to-ship, calendar) still key on Delivered. They
  treat an Invoiced card as not yet delivered.
- The Qt and Tk Schedule tabs show different Status values until Tk is retired.
