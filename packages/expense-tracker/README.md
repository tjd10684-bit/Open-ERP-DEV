# Expense Tracker

Records actual supplier purchases and shop expenses in the selected Open ERP database.
It does not turn estimated Part Builder / Quote Builder costs into expenses.

**Status:** implemented. The legacy workbook was reconciled in a separate review copy, then
imported into the live database after user approval on 2026-10-02.

## Running

Install after `qms-common`, before `master-front-end`:

```powershell
.\.venv\Scripts\python.exe -m pip install --no-deps -e .\packages\expense-tracker
```

Select **Expense Tracker** under **Business Operations** in Open ERP, or launch it standalone:

```powershell
.\.venv\Scripts\python.exe -m expense_tracker
```

The standalone launcher uses the suite's database picker and saved theme.
In API mode, Expense Tracker loads and saves purchases, bills, supplier credits,
suppliers/payees and categories through the API. Qt also uses the workspace API for
attachments; CSV exports stay local. The standalone screen uses its configured Document Folder.

## Expense Entry

- Enter supplier/payee, date, optional supplier purchase reference, and notes once per purchase.
  The reference is text (including leading zeros), not a relationship to customer PO Builder.
- In Qt, select a receipt and **Save** to upload a copy to `300 FINANCE/RECEIPTS/<year>`.
  A failed upload stops the save so you can retry. The purchase stores the workspace link,
  not the path on your PC. Opening a saved receipt downloads a verified private copy.
  Reattach older receipts with absolute PC paths before trying to open them in Qt.
- Supplier choices include active **Supplier** contacts from Contact Registry as well as existing
  active expense payees. The dropdown refreshes when opened; type-ahead also searches contact codes.
  First use saves the registry name as an expense payee without an extra add prompt. A matching
  expense payee is reused case-insensitively, preserving its ID; an inactive payee stays inactive.
  Existing expense payees and history are not renamed or deactivated by later registry edits.
  Finance's Reconciliation > **Create Expense...** uses this same picker and first-use
  resolution. It creates any needed payee only when the expense and bank match are confirmed
  and saved successfully together.
- Add **Per Unit** items (positive quantity, including fractional quantities, times unit price)
  or **Flat Amount** items (no quantity). Each item needs a category and description or supplier
  part number. Supplier part numbers are not automatically linked to manufactured parts.
- Extensions use decimal arithmetic, rounded half-up to cents after multiplication. Unit prices
  may retain precision finer than cents. Tax and shipping are entered as actual receipt amounts,
  separately from items; no automatic tax calculation or allocation.
- Blank tax/shipping means absent; an explicit zero is retained in detail and exports.
- Edit, remove or reorder items; Save writes the purchase and all items atomically.
  Pending item edits must be applied, discarded or cancelled before saving.
- **Open Expense...** opens the Overview register; select and double-click a purchase or use
  **Open / Edit**. New/Open/Duplicate and application close guard against unsaved edits.
  The entry toolbar order is **New Expense**, **Save**, **Open Expense...**, **Duplicate...**,
  **New Supplier Credit**.
- **Duplicate...** creates an unsaved copy with new record identities, today's date and a blank
  reference. Review before saving. A repeated supplier/reference warns, but is allowed for
  split invoices or separate purchase dates.
- **Paid from** is **Business account** by default. Choose **Owner personal funds** when the
  owner paid personally and was not repaid: Finance Reconciliation then needs no bank match
  (the expense leaves the board) and Reconciled Cash counts it on its expense date as an owner
  contribution. Reimbursed purchases stay Business account and are matched to the repayment.
  An expense with a bank match cannot be marked owner-paid until the match is removed.
  Duplicate resets it to Business account; supplier credits are always Business account.
  Finance's board offers the same change as **Owner Paid...**.
- Check **Track as bill in Accounts Payable** for an unpaid vendor bill and optionally enter
  its due date. Finance's Accounts Payable report includes only bills explicitly marked here;
  verified bank allocations reduce their outstanding balance. Supplier credits are not bills.

The module ribbon contains **Manage Suppliers / Payees...** and **Manage Categories...**.
Sixteen supplier names and nineteen category definitions are seeded once, but **no expense
records** are seeded. Names may be edited and entries made inactive without breaking history.
Tax and Shipping are reserved categories and cannot be renamed or made inactive.

Amounts entered must be nonnegative, quantities positive. Use a separate supplier credit
record for reductions; do not make an ordinary expense negative or overwrite the original.

## Supplier credits and refunds

- **New Supplier Credit** creates a credit memo with an issue date, supplier, reference,
  category/item breakdown, optional credited tax/shipping, notes and receipt attachment.
  Enter **positive** magnitudes. Save retains the credit separately from purchases;
  its reporting amounts are negative. A credit must have a positive total.
- Attach the credit memo using the same Receipt control as a purchase. Back up the Document
  Folder separately: database backups include the links but not the files.
- A credit may stand alone. **Credit Links / Applications...** optionally allocates it
  across saved purchases from the **same supplier**. **Related Purchase** identifies
  the original cost only; it does not mark a refund, pay a purchase or consume the
  credit's settlement balance. Each purpose's allocations cannot exceed the credit total.
- **Applied to Purchase** records a dated noncash settlement of an unpaid/unmatched
  purchase. It cannot predate either record or exceed the purchase's remaining balance.
  Applications and bank matches share a capacity guard: the same credit cannot be both
  refunded and applied beyond its total. All changes remain unsaved until **Save**;
  Cancel leaves existing links unchanged. Saved entry shows applied, bank-matched and
  remaining amounts. Bank-matched balances include stale matches conservatively;
  review source-change warnings in Reconciliation before relying on them.
- For an actual bank refund, match the posted deposit to the saved supplier credit in
  **Finance > Reconciliation > Match Sources...**. It reduces cash expenses, **not sales
  revenue or Other Income**. Partial refunds are supported. Refund-only matches cannot
  mark customer invoices paid.
- Alternatively a bank debit can match gross purchase(s) less credit(s) directly.
  Do not also record an application for that same credit usage. For an explicitly
  recorded noncash application, match only the remaining net purchase amount.
- Ordinary expense reports, P&L, breakdowns, forecasts and tax preparation costs reduce
  costs **on the credit issue date**, once. Related/application links are not additional
  negative expense rows. Reconciled Cash uses actual bank allocations/posting dates
  only; issuing/applying a credit alone creates no cash entry.
- Tax categorization/deductibility still needs review, especially prior-year recoveries.
  No tax refund/recovery treatment is guessed. This is not a full accounts-payable ledger:
  no automatic purchases, inferred payments, credit expiry or supplier balance imports.
  Duplicating a credit clears its links/applications and attachment.

## Overview

- Period presets: This Month / Last Month / This Year / All Dates / Custom.
  This Month and This Year run through today, not through the end of the period.
- Apply date, supplier, category and text filters with **Apply Filters** (or Enter in Search).
  Search matches supplier, reference, notes, supplier part, description and category.
- Cards show total recorded expenses, distinct purchases, tax and shipping.
  These are purchase/credit-issue-date net expenses, **not cash paid or accounts payable**.
- Monthly bars and category/supplier breakdowns use the same filtered item dataset as the cards.
  Double-click a breakdown row to filter by it.
- The register defaults to one row per matching purchase; **Show Item Lines** gives a line view.
  **Matching Amount** is the filtered sum; **Whole Purchase Total** includes all its items and
  charges and must not be summed as a filtered expense total.
- Selecting a purchase shows its full detail, explicitly including lines outside the filter.
  Click table headers to sort.
- **Export CSV...** exports matching lines only, with purchase header fields and stable record
  IDs on each line. Text that could execute as a spreadsheet formula is prefixed with an
  apostrophe. Exports use UTF-8 with BOM.
- Both tabs scroll vertically when needed at the shell's minimum window size.

## Storage and recovery

Tables: `expense_suppliers`, `expense_categories`, `expense_purchases`, `expense_lines`,
`expense_credit_allocations`. The additive `expense_purchases.kind` column defaults older
records to Expense; stored credit line/charge amounts remain positive magnitudes.
UUID relationships connect purchases to suppliers and items to categories. Decimal quantities,
prices and charges are stored as readable text rather than binary floating-point numbers;
extensions are derived, never editable or stored as spreadsheet formulas.

All five tables are registered in the suite's JSON exports and relational restore.
Restore replaces seeded reference UUIDs with exported identities, preserving renamed and
inactive entries. An expense export missing any of its four original tables is rejected.
Older snapshots without credit records still restore. A snapshot with credit records but
missing allocations is rejected; restored allocations and settlement limits are validated.
Use an updated application for credit-enabled databases and recovery snapshots on every PC.

General recurring automation, accounts-payable payment tracking, job-cost allocation and
inventory updates are not included.

See [ADR 0017](../../docs/adr/0017-expense-purchases-and-filtered-reporting.md) for these boundaries.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest .\packages\expense-tracker\tests
```

Tests use temporary databases and synthetic purchases. Recovery and shell integration tests
also live under `packages\master-front-end\tests`.
