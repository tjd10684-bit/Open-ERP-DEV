# ADR 0018: Finance management reporting and planning-only assumptions

Date: 2026-10-02

Status: Accepted

## Context

The user requested Finance screens modeled on Loss Report, P&L Report and PL Projections
workbooks, with graphs and reuse of the suite's existing records. Those workbooks contain
stale external links, incomplete category total formulas and a flat reserve that can
produce a negative tax amount. Workbook totals are not equivalent to the suite's partial
source history. The user approved a $5,535 monthly budget and 40% reserve as planning inputs.

## Decision

- Finance reads Invoice Builder's frozen invoice-line extensions by invoice date and
  Expense Tracker's recorded line/charge amounts by expense date. It does not create or
  edit these source transactions. Source navigation delegates to their existing edit guards.
- The overview is management P&L, not formal inventory/COGS, accrual or cash accounting.
  Date coverage and record counts explicitly disclose incomplete history. Full-paid invoice
  values and all-year receivables/aging are separate from invoiced revenue.
- Three tabs provide P&L Overview, source Breakdowns and Projections. They share filtered
  detail datasets, Decimal arithmetic, theme-aware graphs and CSV exports. Shared scrolling
  and report widgets live in `qms_common`.
- Finance owns UUID-keyed scenarios, budget items and one-time adjustments only. Monetary
  values use decimal text, scenario saves are atomic, and category references retain their
  Expense Tracker UUIDs.
- The initial plan seeds the six approved recurring inputs once, totaling $5,535/month,
  plus a 40% flat reserve. No actual workbook data, formula links or hidden $10,000 revenue
  addition are imported.
- Scenario year and forecast cutoff are explicit and independent of the report filter.
  Actual months use recorded costs without adding budget overhead.
- Forecast category budgets are full-month envelopes. Already recorded costs consume the
  matching envelope; only positive remaining overhead is added. Planned extra purchases
  and additional revenue are explicitly additive. Budget dates include full overlapping
  months; no daily proration is implied.
- Scheduled forecast revenue uses remaining priced releases by due month, never total
  already-invoiced quantities. Closed/fully invoiced work is omitted; blanket balances,
  unpriced work, unknown/invalid dates, other years and pre-cutoff dates remain visibly
  excluded. Old due dates are not silently moved.
- Reserve is `max(year-end net, 0) x percent`, not a tax calculation. Progressive brackets
  and formal tax rules are deferred rather than recreating inconsistent workbook formulas.
- Recovery exports all three Finance tables. Restore installs schema without seeding,
  restores expense categories before budgets and preserves scenario/item IDs. Pre-Finance
  or empty planning snapshots can seed the initial plan on first use.

## Consequences

Users can inspect operational performance and compare saved plans without contaminating
actual financial records. Projections are estimates, not orders, payments or tax liabilities.
The suite's history must be completed separately before treating annual totals as complete.
Future formal accounting, partial payments, cash-flow reporting or tax rules require their
own source models and explicit scope decisions.

## Revenue timing extension (2026-10-02)

The user requested received-date, delivery-due-date and expected-payment-date views and
approved including priced released orders that are not yet invoiced. Invoice Date remains
the default actual P&L basis. The overview dropdown additionally supports PO Received Date,
PO Line Due Date, Expected Payment Date and Invoice Payment Due Date.

PO timing value is frozen billed extensions plus priced remaining quantity, including
closed history but excluding blanket balances. It is not the full order value added again
to billed revenue. Missing dates, unpriced remaining work and unrecognized terms are
disclosed rather than silently treated as zero or assigned a substitute date.

Expected payment uses PO line due date plus the latest invoice terms, otherwise customer
terms. The user explicitly approved NET45 as a planning assumption where no terms are saved;
this is flagged per detail row and counted in the overview. Actual invoice payment due
dates still use invoice date plus saved invoice terms, without that fallback.

Non-default modes are labeled order/payment timing rather than actual P&L or cash flow.
Recorded expense dates remain unchanged. Full Year exposes future timing values; YTD retains
its existing cutoff. Revenue breakdowns, source drill-down and CSV exports follow the same
basis; forecasts, receivables and actual source records do not change.

## Reconciliation extension (2026-10-27)

Finance now additionally owns named bank accounts, statement periods, immutable imported
posted activity, allocations, classifications, evidence links and audit events. Reviewed
periods remain freely editable by user decision; persisted fingerprints detect changed
source records and statement context without silently locking other modules.

Matching never creates expenses or changes invoice paid dates. Those source changes are
separate previewed, explicitly confirmed actions. New purchases reuse `save_purchase`
inside the allocation transaction. Full-invoice payment updates check current fingerprints,
reject existing paid dates/partials, and update allocation snapshots atomically.

Confirmed posted Other Income contributes to management revenue, with a separate
Bank Other Income source in breakdowns; it follows bank posting dates even in order
timing views. Owner funds/transfers/loan principal and unresolved refunds are excluded.
This intentionally extends the original read-only-source/planning-only boundary.
Supplier credits and formal partial-payment accounting remain separate future work.

### Reconciled Cash timing

The additional Overview basis uses confirmed posted allocations for both receipts and
payments; it does not combine cash receipts with expense-date purchases. Valid partial
allocations contribute their allocated amounts, and net deposits preserve gross invoice
receipts with separate matched fees. Changed/deleted/overallocated sources are excluded
until reconfirmed. There is no fallback to forecasts, purchase dates or paid-date flags.
Bank Other Income contributes once; owner funds/transfers/loan principal do not.

Reports remain provisional with account coverage and exception notices. Personally paid
expenses require a future structured verified off-bank payment surface, rather than
inferring payments from notes. Gross cash allocations are not approved deduction
categories; the compact tax estimate follows the selected cash net, while the detailed
accountant worksheet and explicit approvals remain independent. Existing invoice-date
reporting and forecast behavior are preserved.
