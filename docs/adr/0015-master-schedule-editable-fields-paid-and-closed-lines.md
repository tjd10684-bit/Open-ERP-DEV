# ADR 0015: Master Schedule - editable notes, paid invoices, and closed lines

**Status:** Accepted
**Date:** 2026-10-01

## Context

Master Schedule replaces the `2026 MASTER SCHEDULE.xlsx` workbook (one row per PO line with
status, price, invoice, invoice due and payment columns). ADR 0003 left it read-only/reporting,
but the workbook is also where the shop records a status the system can't infer yet (material
ordered, outsourced, complete), comments, and payments. Once a line is delivered and paid, the
user wants to close it so it drops out of every working view and total.

## Decision

- **One row per PO Builder line**, with everything else derived: job exists (Job Builder) ->
  IN PROCESS; invoiced quantity (Invoice Builder) -> PARTIAL / DELIVERED, then PAID when every
  invoice on the line is paid. Unit price comes from the latest invoice, else the exact-quantity
  quote. Blanket orders are deferred.
- **Lightly editable**, superseding ADR 0003's read-only stance. A manual status (MAT ORDER /
  OUTSOURCE / COMPLETE, only before invoicing) and a comment are stored in
  `master_schedule_line_notes`, keyed by PO line id. Master Schedule still never creates or
  edits POs, jobs or invoices.
- **Invoice due date** = invoice date + the day count in the terms (`NET30` -> 30 days;
  "Due on Receipt"/COD -> same day; otherwise unknown). It is computed (`invoice_due_date`), not
  stored, and is not printed on the invoice PDF.
- **Paid** is `invoices.paid_date` (invoicing schema v2), owned by Invoice Builder. It is written
  only by `InvoiceStore.set_paid_date` (Mark Paid in either Invoice Builder or Master Schedule),
  never by `InvoiceStore.save`, so a stale open invoice can't erase a recorded payment. Save As
  copies start unpaid.
- **Closing** is manual and only allowed once a line is PAID. It is stored in PO Builder's
  `purchase_order_line_closures` (po_builder schema v2), not as a column on
  `purchase_order_line_items`, because PO saves rewrite those rows. Closed lines are hidden from
  the schedule and its totals; `PurchaseOrderStore.list_summaries(exclude_fully_closed=True)`
  hides POs with every line closed from Job Builder's *Create from PO* and Invoice Builder's
  *Select PO*. PO Builder's own picker and Job Builder's PO browse still list everything.
  Reopen undoes a close.
- All three tables are keyed by PO line id with no REFERENCES (same reasoning as `jobs`), and
  all three are included in recovery exports/restore.

## Consequences

- Deleting a PO or one of its lines leaves orphan note/closure rows; they are harmless (never
  joined to anything) and can be swept later if needed.
- A paid invoice can cover several PO lines; marking it paid from one schedule row marks it paid
  for all of them, which matches reality.
