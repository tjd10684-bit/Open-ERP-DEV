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
- **Qt Schedule status shows the board column, in the Qt client only.** Tk, the close rules and
  the Production filter keep NEW / IN PROCESS / COMPLETE / DELIVERED. In Qt:
  - the Status column shows the card's column;
  - Cancelled, Cancellation Hold, Closed and Blanket override the column;
  - an out-of-sync traveler is a warning icon with a tooltip, not an "/ OUT OF SYNC" suffix.

  **Set Status...** on a board line works exactly like dropping the card on that column: the same
  rules and Undo. BLANKET / (Automatic) still go through the manual-status API.
- **PO groups.** In Qt's Complete column, two or more cards from one PO are boxed together. Each PO
  gets its own color, and the header shows "n of m lines complete". Dragging the header moves
  the whole PO to Invoiced or Delivered, one card at a time, with a single Undo.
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
