# Finance

Management P&L, source-record breakdowns, receivables, editable planning scenarios and
Schedule C expense preparation. Finance reads Invoice Builder, Expense Tracker and Master
Schedule; it owns planning assumptions, tax-category mappings and bank reconciliation evidence.
Saving a budget, forecast, tax mapping or suggested match never creates an invoice or expense.
Reconciliation provides separate, explicitly confirmed source-record actions.

## Running

Select **Finance** under **Business Operations** in Open ERP. Its six tabs are
**P&L Overview**, **Breakdowns**, **Projections**, **Tax Preparation**, **Reconciliation** and
**General Ledger**. Light/dark themes, sortable tables,
scrolling at smaller window sizes and CSV exports are supported.

Install the local source packages first, following the root [README](../../README.md).
Install Finance before reinstalling Master Front End:

```powershell
.\.venv\Scripts\python.exe -m pip install --no-deps -e .\packages\finance -e .\packages\master-front-end
```

### API migration status

In API mode (the default; `OPEN_ERP_API=0` turns it off), all six Finance tabs read and write through the same ERP API host. This
includes planning scenarios, tax mappings, reconciliation, ledger reports, manual journals and
reversals, reviewed cash postings, opening balances, and period close/reopen. Without API mode,
Finance keeps its standalone database workflow.

The API host stores and verifies original bank imports in its configured Document Folder.
In Qt, **Transaction > Attach Evidence...** uploads a copy to `300 FINANCE/RECEIPTS/<year>`
and saves the returned link on the transaction. If someone changed the transaction, refresh
before trying again. The upload does not overwrite the previous evidence.
CSV, PDF and interactive report exports stay where you choose on the desktop. Qt downloads
supporting files through the API; it does not need a mapped drive.

### General Ledger

The General Ledger tab provides a chart of accounts, trial balance, cash-basis profit and
loss, balance sheet, cash flow, accounts payable aging and account detail reports. Reports
can be exported to PDF.
Manual journal entries are supported; posted entries are balanced in integer cents and
immutable, and corrections use reversing entries. Finance can preview source-based cash
postings before posting them. Matched bank activity uses the bank-posted date. Owner-paid
expenses post against owner contributions. Historical receipts without a verified bank source
use a separate clearing account and remain visibly identified for follow-up; unmatched or
stale records are held for review rather than guessed. The cash-flow report separates operating,
investing and financing activity; unclear offsets remain in an unclassified section. PDF exports
are provided for accountant review and are not tax approval.

Materials, outside processing and contract labor are provisionally grouped as cost of goods
sold. Review these classifications and the existing Finance tax mappings with your accountant.
Use **Opening Balances...** to preview and record verified balances as of January 1, 2026.
Enter positive normal balances for Asset and Liability accounts, then have the owner or accountant
confirm against source records before posting. Unentered amounts remain unknown; enter `0.00`
only when records confirm a zero balance. Use **Add Account...** to add non-bank assets or
liabilities such as equipment or loans. The difference is shown against Opening balance equity.
The confirmation is one-time and retained in recovery exports; corrections require a reversing or
adjusting journal. The ledger reports flag unverified opening amounts and do not infer a starting
balance from the first imported bank statement.

Mark an expense **Track as bill in Accounts Payable** and optionally enter its due date to
include it in the Accounts Payable report. Only explicitly marked bills appear there; existing
expenses are not assumed unpaid. Confirmed bank allocations reduce the open balance, and
owner-paid expenses are excluded. Bills without due dates remain visible without an aging bucket.

Use **Reconciliation > Bank Rules...**, **Posting accounts** tab, to add case-insensitive
description-contains rules for active Income or Expense accounts. A single matching rule suggests a
posting in **Preview Cash Postings...**; it does not alter reconciliation classification or post
automatically. Overlapping rules, incompatible account types and credit-card transactions remain
in review. The **Payee hints** tab is described under [Payee hints](#payee-hints).

For standalone use, run `finance` or `python -m finance`. Standalone reports use the same
database picker, but source navigation requires the Open ERP shell.

Use **General Ledger > Period Close...** only after the month is complete. A close requires
continuous verified statement coverage for each bank account, current reviews with zero
differences, no unresolved reconciliation exceptions, and no pending cash-posting candidates or
review items. Closed months reject new journal postings, edits to reconciled activity, statement
changes, and changes to source records dated or matched to the month. Reopening requires Open ERP administrator
permission and a reason; close and reopen actions are retained in the recovery export audit log.
Open ERP's permission controls are an operational guard, not a protection against direct access to
the shared SQLite database.

## Reconciliation

Select the account, then use the shared **Report Year** and month controls at the top
of Finance. Reconciliation offers January through December; other report tabs retain
Year to Date and Full Year. Month selections apply immediately, and switching back
to reports restores a previously selected whole-year/YTD range. There is no separate
statement-date selector. **Edit Account...** renames the selected account without
changing its type, transactions, matches or review state.

The board shows transactions posted within the calendar month, including records
from multiple bank statements. Statement checks retain their actual dates and full
activity: a cross-month statement is never balanced against only the visible month's
transactions. Days with no transactions are normal; the last transaction date does
not define the month or statement end. Browsing an empty month creates no records.

**Statements** contains whole-statement review exports and interactive reports.
Statement dates and balances come from the selected month and bank files; there is
no manual statement entry. **Mark Reviewed...** records your review of a whole
statement after checking its balances; if several statements overlap the month,
choose the one to act on. If the month has no verified statement yet, it explains
which Bank Files step comes next.
**Export Current Tab...** exports the
calendar month's transactions with separate statement-check rows. The top
**Refresh / Apply** also refreshes reconciliation.

### Bank Files

Select the account and month, then choose **Bank Files...**. The helper has three
drop boxes (drag a file from your downloads or use **Browse**):

- **In-progress CSV** - posted activity so far this month. The helper shows the latest
  saved in-progress CSV for the month.
- **Complete CSV** and **Statement PDF** - the final bank CSV and its statement. The
  import starts once both files are present.

Every import shows a preview first; declining it saves nothing. Original files are
copied into the ERP document folder under `300 FINANCE\BANK STATEMENTS\<account>`,
with their SHA256 hashes, and are never moved, changed or overwritten. In-progress
copies are saved as `YYYYMMDD original-name.csv` using the upload date, so they sort in
upload order; a second upload on the same day with different content gets `-02`.
The complete CSV and PDF keep their bank file names. The helper's status line checks
the month's saved originals against their recorded hashes and reports missing or
changed files.

### Working on an in-progress month

Drop the bank's CSV into **In-progress CSV**. If the month has no statement yet, the
first confirmed import starts it as an in-progress month for the selected calendar
month. No statement PDF or opening/closing balances are required: unknown balances are
stored as blank, never as zero or an estimated bank balance. **Mark Reviewed...**
explains that verification is pending until the statement arrives. The CSV must
contain only posted dates within the month.

Both balance-free PNC formats below are supported, as are the existing running-balance
CSVs. Posted transactions can be matched and classified normally; pending entries
remain excluded. Reports show **Balance verification pending**, and cash-management
totals remain provisional. Bank categories do not automatically classify transactions.

Download a month-to-date CSV from the same bank export menu when updating and drop it
into the same box. Previously imported rows and their matches are retained, and new rows
are added. Dropping an identical file again reports that it is already saved. Ambiguous
overlaps, changed descriptions without statement verification, or changed running
balances stop the import rather than guessing.

When the statement arrives, drop the final three-column or five-column PNC CSV into
**Complete CSV** and the matching statement PDF into **Statement PDF**. Review the
preview before confirming. This completion step checks all existing activity against
the verified statement, fills in its balances and dates, and adds remaining statement
transactions while preserving existing IDs, matches and classifications. It also works
when the final CSV was already imported provisionally. Unknown transaction balances
become verified statement end-of-day balances. Extra or ambiguous existing activity,
conflicting bank evidence, or overlapping statement periods stop completion.

Completion does not mark the month reviewed or change invoice paid dates. Resolve or
document remaining exceptions and then use **Mark Reviewed...**. Recovery exports retain
the in-progress state and unknown balances. Older readable recovery exports remain supported.

### Reconciling a completed statement

1. Add a named Checking or Credit Card account. Do not mix accounts in one import.
   Card accounts currently use the **signed cash-movement convention** (purchases
   negative, payments/credits positive); positive-debt card statement formats need a future
   adapter. Account type alone does not transform signs or implement a credit-card ledger.
2. Select the year and month, open **Bank Files...** and drop the complete CSV and
   statement PDF. If the month was never started, the statement is created from the
   PDF's dates and balances; there is no manual statement-creation screen. A statement
   for a different month is rejected - select that month first.
3. Supported CSV formats:
   PNC's default posted-transactions export is supported unchanged:
   `Date,Description,Withdrawals,Deposits,Category`, with `MM/DD/YYYY` dates,
   negative withdrawals and positive deposits. Each row must have an amount in exactly
   one of those two columns; leave the other blank as exported by the bank. Bank categories
   remain in the original CSV and do not automatically classify ERP transactions.
   The older three-column `Transaction Date,Transaction Description,Amount` format is
   also accepted. Neither has balances, so the complete month always pairs the CSV with
   its text-based PNC statement PDF. The legacy running-balance export
   `Transaction Date,Transaction Description,Amount,Balance` (ISO dates, newest first,
   every running balance verified) is accepted in the in-progress box.
   Pending rows (`PENDING - MM/DD/YYYY`, balance `PENDING`)
   remain import evidence but never enter posted totals or automatically become expenses.
   Exact file reimports are skipped per account. For CSVs with running balances, overlapping
   posted rows are also skipped. Identity uses
   date, description, signed cents, running balance and duplicate occurrence. Ambiguous
   changed balances are rejected rather than silently replacing bank history; inspect
   the export first. Identical repeated rows get a warning and retain their occurrences.
   The importer checks statement totals, daily balances and the posted dates/amounts in
   both files; if they differ, the error lists each date and amount found in only one file.
   For PDF-verified imports, existing activity within the PDF's dates is checked against
   the entire statement, regardless of differences in PNC's description wording.
   A complete date/amount/count match is skipped as already imported. Partial overlaps
   are rejected before any import rows are saved, even when each existing date/amount
   group is complete. The error lists the differing counts; existing transactions and
   matches are left unchanged. The in-progress completion workflow above is the only
   exception that can add remaining statement transactions to an interim period.
   Review the account and descriptions yourself.
   Stored balances for newly imported entries are explicitly labeled end-of-day, not
   individual transaction balances. Identical repeated charges on the same day are
   imported separately with a warning in the preview; confirm them against the bank
   statement. The PDF verifies only through its stated end date.
   For an older import without saved originals, drop the exact original CSV (and its
   PDF) into the helper. Open ERP finds the import by hash, checks each file against its
   recorded hash and links it without reimporting transactions or altering matches.
   Existing links are verified and reused, not replaced. If a copy or database operation
   fails, follow the error message; verified copies may remain in the document folder.
4. The reconciliation board shows expense purchases dated within the selected month,
   plus earlier expenses not yet fully matched (banks often post a few days later),
   bank debits, bank credits, and
   invoices not yet fully matched to deposits, with their customer PO references. A
   Master Schedule paid date does not remove an invoice: it stays from its paid-date month
   until matched (invoices paid before the account's first imported bank line are left off).
   A delivered PO line without full
   invoice coverage is shown as an invoice-required exception, not as a matchable payment.
   The shop board normally requires invoice coverage before delivery.
   Existing links are drawn between cards: solid green when both sides are fully matched,
   dotted yellow for partial matches, and dotted red for changed sources. Red cards need
   attention, yellow cards are partial, green cards are matched, and gray bank cards are
   classified. A blue dashed line is an unconfirmed suggestion based on equal remaining
   amounts. A solid blue line also matches a payee hint (see [Payee hints](#payee-hints)) and
   is a higher-confidence suggestion. Invoices paid together (same paid date and the same payment document, even when
   Invoice Builder filed a separate copy for each invoice) are also suggested together for a
   bank credit within 7 days of the paid date when their remaining amounts add up to it.
   A suggestion does not prove that the records belong together. Toggle suggested links off
   if desired. Confirmed connected cards are grouped and aligned where possible; groups
   with several links are centered together. Suggestions do not rearrange cards.
   Search filters cards while keeping selected and connected records visible. Use the
   horizontal scrollbar if the wider link spaces extend beyond the window.
   **Review Warnings...** shows the complete list when the summary is abbreviated.

   Drag a source onto a bank entry, click a blue suggested line, or select both cards and
   choose **Link Selected...**. Review the additional amount and confirm before saving.
   Existing allocations are preserved, and all source-capacity and stale-record safeguards
   still apply. The card represents the entire expense purchase, not an individual
   Expense Tracker item line; use **Open Selected Source** to inspect its breakdown.
   **Owner Paid...** marks the selected unmatched expense card as paid from owner personal
   funds after confirmation (the Expense Tracker **Paid from** field). It then needs no bank
   match and leaves the board, candidates and suggestions. Reimbursed purchases stay
   Business account and are matched to the repayment instead. On a paid, unmatched
   invoice card, **Owner Paid...** records that the customer paid into the owner's personal
   account (Invoice Builder payment method **Owner personal account**); the invoice then
   needs no bank deposit and leaves the board, candidates and suggestions. Unpaid or
   matched invoices are refused. Owner contributions are left as classified.
   Existing links to expenses dated outside the period remain intact; the bank card flags
   them and selecting it displays the linked expense details. Compact cards may abbreviate
   long text. **Match Sources** still allows reviewing sources outside the period.
   After a fully eligible invoice match, the board offers the separate, explicitly confirmed
   action to mark invoices paid. Partial payments are not marked paid.

   Alternatively, select a bank entry and use **Match Sources**. Exact remaining amounts are suggested first;
   they are never automatically accepted. Ctrl-click for grouped invoice/purchase payments,
   then specify each allocation. One source can have several partial bank payments, but
   total allocations across *all accounts* cannot exceed its recorded amount.
   For net deposits, include existing fee expenses: invoice allocations are additions,
   fee expenses are deductions. Create the documented fee in Expense Tracker first.
   No receipt attachment alone proves a match or tax deduction.
5. **Classify / Clear** handles owner contributions/draws, transfers, loan principal,
   account verification and bank Other Income. It explicitly replaces existing matches.
   Use Notes/Evidence to explain decisions; Attach Document files a managed copy.
   **Other Income requires a posted credit and confirmation**, appears separately as
   Bank Other Income in Revenue breakdowns, and contributes once to Overview net and
   projections on the bank posting date, regardless of invoice/order timing basis.
   Owner funds, transfers and loan principal do not affect P&L. Interest/fees should be
   separate expenses. Refund Pending Allocation remains an open exception, not sales
   income or a guessed reduction of a purchase. Once documented, enter a Supplier Credit
   in Expense Tracker and match the actual bank refund to it. Supplier credits appear
   as Expense sources labeled SUPPLIER CREDIT, without enabling fee candidates. They
   reduce cash expenses rather than becoming sales income. Existing pending refunds
   are not converted automatically.
6. **Create Expense** is a separate preview/confirmation action for an unmatched debit.
   It creates a new gross flat-amount purchase and its match in one transaction, using
   active expense payees and Contact Registry suppliers through the same refreshing,
   name/contact-code searchable picker as Expense Entry. First use creates or reuses the
   accounting payee inside the expense-and-match transaction; cancelling or a failed save
   leaves no new payee. Inactive payees remain unavailable. Add an unknown supplier in
   Contact Registry or Expense Tracker first. Same-total purchases require additional
   duplicate confirmation. Enter itemized tax/shipping in Expense Tracker instead when
   known; do not invent a breakdown. Expense date is editable independently of posting.
   **Record Invoice Paid** is also separate and explicit: only previously unpaid invoices
   fully covered by this deposit qualify (including documented net-deposit fees).
   Partial allocations remain bank evidence, not an invoice partial-payment ledger.
   Existing paid dates are never silently overwritten.
7. Check `opening + activity - closing = 0`, inspect **All Open Items** across accounts
   and periods, then Mark Reviewed. You can acknowledge visible exceptions; Reviewed is
   not proof of completeness or tax approval. Reviews remain freely editable.
   Changes to allocations, sources, imports, statement balances or prior-period context
   produce Changed Since Review warnings. A later period checks its opening against the
   preceding closing. Re-review explicitly; there is no hard lock/reopen workflow.
8. Export Review includes bank totals, classification summary, exceptions, source IDs,
   allocation evidence and import hashes. Match-detail and summary rows repeat bank
   evidence and must **not** be summed as additional money. This is a supporting bank
   review, not a finished cash-basis tax return or approved deduction-category packet.

**Reports > Interactive Report...** in Qt (**Statements > Interactive Report...** in the
standalone screen) creates a new portable folder for the chosen statement.
Open `report.html` in a browser to see bank transactions beside their matched purchases
and invoices; expand a purchase to see its item lines, tax, shipping and receipt link.
Partial, changed and unresolved matches remain visible. Matched invoices show their
paid status and, when available, saved invoice PDFs and payment documents. Bank
import filenames and hashes are shown, with links to retained originals that pass
hash verification. Missing or changed originals are flagged rather than included.

The export includes a `documents` folder with one copy per distinct file content and a
`printable.pdf` with the report summary followed by available PDFs and images. Qt verifies
each download; the standalone screen copies from its configured document folder. The
HTML button opens it in a PDF viewer for printing; it does not print automatically.
Supported additional document types are copied and linked but cannot be included in
the printable PDF. Verified statement PDFs are included; CSVs are linked but not printed.
Missing, outside-root, working, unsupported or unprintable files
are reported in the report warnings. Source records and documents are unchanged.
The folder contains financial information and should be shared and stored carefully.

All new data, audit events and stable source fingerprints are in SQLite and the Finance
JSON recovery export. Older snapshots restore with empty reconciliation tables; incomplete
new reconciliation table sets fail recovery visibly. Back up the ERP document folder
separately: database and JSON recovery backups do not contain the stored bank files.
The first version uses the repository's existing SQLite backend; it does not claim tested
PostgreSQL support, direct bank feeds, automatic credit posting or cross-account transfer
pairing. No live workpapers or records are migrated automatically.

### Payee hints

Equal amounts alone cannot tell two $50.00 debits apart when two $50.00 expenses are open.
The bank description usually can. A payee hint says "a bank line whose description contains
this text was paid to (or by) this supplier or customer". Add hints under
**Reconciliation > Bank Rules... > Payee hints** with **Add Supplier Hint...** (withdrawals and
supplier refunds, matched to Expense Tracker suppliers) or **Add Customer Hint...** (deposits,
matched to the customer named on invoices). Text matching ignores case; customer names also
ignore extra spaces.

Suggestions still start from an equal remaining amount. A hint then changes the result:

| Bank line | Record with the equal amount | Suggestion |
| --- | --- | --- |
| No hint matches the description | Any | Dashed blue (amount only) |
| A hint matches and names the record's payee | Same payee | Solid blue (amount and payee agree) |
| A hint matches but names a different payee | Different payee | Not suggested |

For example, with hints `CONTOSO SUPPLY` → supplier Contoso Supply and
`FABRIKAM METALS` → supplier Fabrikam Metals, the bank lines
`CONTOSO SUPPLY 0412 -50.00` and `FABRIKAM METALS ORD -50.00` each draw one solid
line to their own $50.00 expense instead of four dashed lines. If several hints match one
description and name different payees, no hint applies. **Match Sources...** also lists
payee-matching records first among equal amounts. A solid line is still only a suggestion;
review the records and confirm every link. Hints never classify, match or post anything.

Hints are your own business data. They are stored in your database and included in the
Finance recovery export, and are not shipped with Open ERP. A repeatable way to build them
from work you have already confirmed:

1. Reconcile a few months by hand first so that the confirmed matches reflect real payees.
2. List the confirmed matches as bank description → supplier (debits) or customer (credits),
   and group them by the distinctive part of the description, such as the merchant name
   rather than card numbers, dates or reference numbers.
3. Propose a hint where the same text has matched the same payee more than once. One-off
   payees can wait until they recur.
4. Skip generic text such as `DEPOSIT`, `MOBILE DEPOSIT`, `CHECK` or `ZELLE` alone; those
   lines come from many payers, so a hint would hide correct suggestions.
5. Resolve inconsistencies before adding a hint: a payee recorded under two different
   suppliers, or under a catch-all supplier such as `OTHER`, should be cleaned up in Expense
   Tracker first, or left without a hint.
6. Keep the text long enough to be specific (at least three characters, usually the full
   merchant name) and check that it does not also appear in other payees' descriptions.
7. Review the list, add the hints, then check that the board's solid lines point where you
   expect. Disable a hint (**Enable / Disable**) rather than deleting it while you test.

## Reconciled Cash P&L timing

Select **Reconciled Cash** in Overview's Revenue Timing control. In this mode the
control changes **both receipts and expense payments**, not just revenue dates:

- Confirmed posted invoice allocations are receipts on the bank posting date.
  Partial/grouped payments contribute only their allocated amounts. Confirmed posted
  Bank Other Income is included once. Owner funds, transfers and loan principal are not income.
- Confirmed posted expense allocations are costs on the bank posting date, even if the
  original purchase/invoice date is in a different month. Net deposits show gross invoice
  receipts and separately matched fee expenses, rather than treating the net deposit as
  gross sales or counting fees twice.
- Changed/deleted/overallocated source matches are excluded until reconfirmed.
  Valid partial bank allocations contribute their confirmed portion with an exception.
  Unmatched activity, unresolved refunds, pending charges, unpaid purchases and
  other off-bank costs have **no fallback** to purchase dates, paid-date flags,
  order values or projections. The explicit exceptions: expenses marked **Paid from:
  Owner personal funds** count as costs on their expense date (as owner contributions,
  net of applied credits) under **Owner-paid expense - deduction unreviewed**, and give no
  "No confirmed bank payment" warning; paid invoices with payment method **Owner personal
  account** count as receipts on their paid date (received by the owner, an owner draw).
- Totals are explicitly **PROVISIONAL cash-management figures**, not approved taxable
  profit. Account/statement coverage, unreviewed periods and excluded activity appear in
  timing warnings; use **View Timing Exclusions** for the full list. A reviewed month does
  not establish that every business account or personal-funded cost is represented.
- Overview charts, Revenue/Expense breakdowns and exports use the same allocations.
  Expense payments remain gross amounts under **Matched cash payment - deduction
  unreviewed**; partial payments do not imply a particular item/tax/shipping or deductible
  category allocation. Details retain source references and bank transaction IDs.
  Historical order values are omitted in this mode. Receivables retain their separate
  source-status meaning, and the Projections tab retains its existing planning basis.
- The compact Tax Preparation percentage estimate follows this displayed cash net when
  selected, retaining its provisional warning. The detailed accountant worksheet and
  category-approval workflow stay unchanged: inventory/COGS, capital assets, meals,
  tax treatment and business-use allocations still need explicit review. Selecting
  Reconciled Cash does not approve any deductions or produce a filing-ready return.

Finance CSV exports retain the provisional coverage/exclusion notices. Expense and
revenue details are supporting records, not permission to sum repeated export summaries.

## Tax Preparation

An accountant-preparation worksheet for a sole proprietor/single-member LLC filing
Schedule C, with a separate estimator using 2025 tax rules as its basis for any
selected report year. Neither is a complete tax return.

- Select **Report Year** and **Refresh / Apply**. Tax Preparation always covers the full
  selected calendar year through today, independently of the period and revenue-timing
  controls used by other tabs. Future-dated costs are excluded.
- **Cash-basis assumption:** the user chose to treat Expense Tracker's expense date as
  its payment date. Purchases have no verified payment ledger; unpaid bills and payment
  dates must be checked with the accountant. The warning is displayed and exported.
- Summary and detail use actual saved Expense Tracker lines, including separately
  entered purchase tax/shipping. Amounts reconcile to recorded purchase costs, not tax
  deductions. Forecasts, budgets, unpaid invoice estimates and historical orders are
  excluded. Income, inventory/WIP, assets/depreciation, payroll completeness, missing
  expenses, mixed business/personal use and restricted deductions need separate review.
- Select a shop expense category, select an accountant preparation category, then
  **Save Mapping**. Categories start **Unmapped / accountant review**; nothing is silently
  classified as deductible. Mappings are saved by category UUID, survive renames/inactivation
  and apply across all years. They do not modify purchases or the other Finance reports.
  A mixed category needs source review; one category mapping cannot split a transaction.
- Standard operating categories are offered along with separate review buckets for
  manufacturing/inventory, capital assets, purchase sales tax/freight allocation, meals,
  donations and non-operating/nondeductible spending. No deduction percentages, business-use
  limits, depreciation elections or automatic inventory adjustments are calculated.
- **Show unmapped only** filters transaction detail, not the all-cost summary or export.
  **Open Expense** or double-click a detail row opens the source purchase in the main suite.
  Receipt presence means a link is recorded, not that its file was verified.
- **Export Tax Review...** or the top **Export Current Tab...** exports CSV with assumption
  notices, every category mapping, category totals and all selected-year transaction details,
  including stable purchase/line IDs and receipt links. SUMMARY and DETAIL repeat the same
  costs; do not add them together. Source records/mappings refresh before export.
- Mappings are included in SQLite backups and Finance JSON recovery exports.
  Pre-tax-page snapshots restore with no mappings. Receipt contents still require document
  backups; recovery retains only their links.

Category reference: [IRS Schedule C instructions](https://www.irs.gov/instructions/i1040sc)
and [IRS business recordkeeping guidance](https://www.irs.gov/businesses/small-businesses-self-employed/what-kind-of-records-should-i-keep).
Have the accountant verify the rules for the tax year and the business's actual treatment.

### Tax estimate (2025 rules basis)

The compact **Tax estimate - business planning only** row shows editable **Basic federal %**
and **State %**, the exact net displayed on P&L Overview, and estimated federal-plus-state
burden: `max(net, 0) x (federal % + state %) / 100`, rounded to cents.
It follows the Overview's selected year, period and revenue timing, not the full-year
expense-review total. Non-invoice timing is explicitly labeled as a timing estimate.

Suggested federal effective-rate bands include self-employment tax and use the
2025-based Single/no-other-income examples: positive net up to $25,000 = 16.5%;
through $50,000 = 19.6%; through $75,000 = 20.7%; through $100,000 = 22.6%;
through $150,000 = 25.2%; above $150,000 = 26.4%. Above $200,000 a visible warning
identifies 26.4% as a placeholder requiring review. Zero/negative net suggests zero;
no tax refund is inferred from a loss. These are deliberately simple planning bands,
not statutory marginal brackets or a smooth tax calculation. Period net is not annualized.

The federal suggestion resets when displayed net changes; otherwise an override survives
refresh. **Use Suggested Federal %** restores it manually. State starts at **3.07%**;
hover over its field for the PA-default explanation. Both fields accept 0-100% with
up to two decimal places; invalid text clears the estimate and displays an error.
Rates are session-only. Local taxes, credits and payments are excluded: compare the
estimate with funds set aside, but do not treat it as proof taxes are covered.
Accountant mappings, gross costs, detail and exports remain unchanged.

Select any **Report Year**, refresh, then
**Detailed Accountant Estimate (2025 Rules Basis)...** for the separate detailed worksheet.
The worksheet reloads costs/mappings when opened and holds a fixed source snapshot while
open. **ESTIMATE ONLY:** 2025 forms, brackets, deductions and thresholds are used for
every selected year, without inflation or law-change adjustments. These are not verified
rules for the selected year and must not be used for filing. The dialog and CSV identify
both the selected report year and the 2025 calculation basis.

Current/future and other partial-year reports are allowed. The worksheet shows the source
cutoff and warns that recorded costs are **not annualized**. Enter full-year income and
any remaining-year deduction assumptions explicitly, without duplicating recorded approvals.

- Category mappings alone approve **nothing**. All approval fields start at zero; enter
  only reviewed Schedule C deduction amounts up to each bucket's gross recorded cost.
  Unmapped, personal, nondeductible and donation buckets cannot be approved here.
  Map/review the source first. Meals, vehicles, inventory/WIP and assets still require
  review: there is no automatic 50% rule, capitalization election or purchase-equals-COGS
  assumption. Additional reviewed COGS/depreciation/other deductions can be entered
  separately, but must not duplicate category approvals.
- Enter verified full-year cash receipts net of returns and before COGS. No invoices,
  order estimates or paid-invoice guesses are prefilled. Provide W-2 federal, Social
  Security and Medicare wages separately; their tax bases may differ.
- Supported situation: Single, under 65, not blind/dependent, full-year PA resident,
  one active qualifying Schedule C business, standard deduction, ordinary income only.
  No business losses, other businesses, QBI loss carryforwards, special SE rules, capital
  gains/qualified dividends, AMT preferences or special deductions. Confirm this scope
  explicitly before calculating. AGI above $200,000 or taxable income before QBI above
  $197,300 is rejected, not approximated using the wrong rules.
- Federal components include the $15,750 standard deduction, Schedule SE's 92.35% earnings
  factor, $400 net-earnings threshold, $176,100 Social Security base less W-2 SS wages,
  Medicare/Additional Medicare and the limited 20% QBI deduction. Eligible SE health
  insurance/retirement adjustments reduce both AGI and QBI; other reviewed AGI adjustments
  do not reduce QBI. Income tax uses bracket arithmetic, not the mandatory filing tax
  table below $100,000, so filing/rounding differences are expected.
- PA uses 3.07% of separately reviewed taxable business profit and other PA taxable
  income. Federal SE, standard and QBI deductions do not automatically reduce PA/local
  income. Signed PA/local business-profit adjustments allow accountant-reviewed
  differences. A loss in business profit does not offset wages/other income classes.
- Location context is **Chippewa Township / Blackhawk School District**, same home/work,
  full year. The worksheet does **not** claim a verified selected-year local rate/PSD code.
  Enter local taxable wages, the confirmed resident EIT **percent**, and the applicable
  annual LST liability **after exemptions**. Zero is an explicit confirmed zero; a blank
  remains unknown. Missing local inputs withhold combined liability/balance and mark the
  estimate **INCOMPLETE**, even though known components/subtotal remain visible.
- Liability is separate from withholding/estimated payments. Federal, PA, EIT and LST
  balances show liability less that jurisdiction's payments; negative balances indicate
  potential overpayments. These are **baseline estimates before credits**. EIC, PA tax
  forgiveness, other credits, Marketplace reconciliation, penalties, business-specific
  taxes and employee/employer payroll or sales/property taxes are not calculated.
- Editing any input clears stale results. **Export Estimate CSV...** recalculates and
  retains scope warnings, source snapshot context, every input, gross costs, explicit
  approvals, source cost IDs, components and official reference URLs. Cost/source rows
  repeat the same costs and result rows include intermediate calculations: do not sum
  every row.
- Inputs/approvals are session-only, not stored in SQLite or recovery exports. Export
  before closing to retain the worksheet; closing unexported changes requires confirmation.
  Opening the worksheet again intentionally starts fresh with zero approvals.

Rules: [2025 brackets, Table 3](https://www.irs.gov/pub/irs-drop/rp-24-40.pdf),
[2025 Form 1040](https://www.irs.gov/instructions/i1040gi),
[Schedule SE](https://www.irs.gov/instructions/i1040sse),
[Form 8995](https://www.irs.gov/instructions/i8995),
[PA personal income tax](https://www.pa.gov/agencies/revenue/resources/tax-types-and-information/personal-income-tax),
and [DCED local tax lookup](https://dced.pa.gov/local-government/local-income-tax-information/).
Verify tax-year-specific guidance with the accountant before filing; the application
does not fetch rates or transmit financial inputs online.

## P&L Overview

- Choose a report year and Year to Date, Full Year or an individual month; click
  **Refresh / Apply**. Prior-year YTD covers the entire year; future-year YTD is empty.
- Revenue is the sum of saved invoice-line extensions by **invoice date**, regardless
  of payment status. Frozen extensions are converted to Decimal and rounded to cents.
- The **Revenue Timing** dropdown refreshes the overview immediately:
  - **Invoice Date** (default): actual invoiced revenue, preserving the original P&L.
  - **PO Received Date**: priced order value, including unreleased blanket remainders,
    in each order's received month.
  - **PO Line Due Date**: the same order value in each line's delivery-due month.
  - **Expected Payment Date**: order line due date plus latest saved invoice terms,
    otherwise customer terms. NET45 adds 45 calendar days. If neither has saved terms,
    the user-approved **NET45 planning assumption** applies, flagged in detail and
    counted in the overview note. Unrecognized terms are excluded explicitly.
  - **Invoice Payment Due Date**: only existing invoiced value by invoice date plus
    that invoice's saved terms. Unknown terms are excluded; the planning fallback never
    changes actual invoice due dates or receivables aging.
- PO-based timing includes priced uninvoiced releases and closed historical lines.
  Value = frozen billed extensions + remaining quantity at the schedule's current price,
  not billed value plus the full order value. This preserves partial-shipment prices
  without counting billed work twice. Unpriced remaining work is excluded with a notice;
  any known billed value remains included.
  For uninvoiced work, the schedule uses the saved PO unit price before an exact-quantity
  quote match. Once invoiced, the latest invoice price takes precedence. A PO estimate
  improves order timing and schedule forecasts only; it creates no actual revenue or receivable.
- Explicit **Blanket** lines contribute only their remaining unreleased quantity:
  original quantity minus linked release quantities (and any directly invoiced quantity),
  clamped to zero. This reuses Master Schedule's release allocation, including closed releases
  and allocation across duplicate part/revision lines. Zero remainders drop out of timing views.
  The remaining balance is assumed due on the blanket line's saved due date; Expected Payment
  adds customer terms using the same terms/fallback rules as other orders.
  Linked releases contribute their own values on their own dates, never the parent remainder
  again. Different release prices remain independent. Blanket balance pricing uses the saved
  PO price or the quote for the original ordered quantity, not a new quote tier each time the
  remaining quantity changes. Detail/CSV identifies the unreleased quantity and due-date
  assumption. Missing prices/dates are disclosed, not guessed.
  Actual invoice revenue, receivables and the production-schedule Projections remain unchanged.
  Legacy **Standard** lines manually marked BLANKET still lack explicit release links and are
  excluded with a notice; no links or conversion are guessed. Imported historical order prices
  retain their separate historical-only treatment.
- Only POs received by today and invoices issued by today enter timing views. Missing or
  invalid selected dates are excluded, not reassigned. Timing exclusions can be inspected
  with **View Timing Exclusions**. Choose **Full Year** to see future due/payment months;
  payment terms can push values into the following report year.
- Non-default views are labeled **order/payment timing**, not actual P&L or cash flow:
  they show timing value, value less recorded expenses, and a timing-difference ratio
  rather than accounting profit/margin. They include paid history, not just unpaid balances.
  Expenses always remain on recorded dates through today, and no projected expenses are
  added here. Saved Projections, receivables and actual payment deadlines are unchanged.
- Expenses are recorded purchase-line amounts, including separate tax and shipping,
  by **expense date**. Actual reporting excludes future-dated records.
- Summary totals, monthly revenue/expense bars, cumulative net, margin and a monthly
  table use the same period. Click a monthly bar or double-click a monthly row to
  inspect that month's sources in Breakdowns.
- Coverage displays source-date spans and monthly record counts. Missing historical
  records do not establish zero business activity or a complete year.
- Receivables are **all unpaid invoices as of today, across all years**, not just the
  selected report period. Overdue totals exclude unknown due dates; those invoices
  remain visible in receivables. Aging supports Not Due, 1-30, 31-60, 61-90, 90+ Days,
  and Due Date Unknown.
- Collected invoice value is reported separately by the full-paid date in the selected
  period. There is no partial-payment ledger; this is not a cash-flow report.

This is **management P&L**, not formal accounting: recorded purchases are deducted when
entered, not consumed as inventory/COGS; depreciation, accruals and unrecorded costs are
not inferred.

## Breakdowns

### Historical order prices

Imported schedule unit prices are stored separately from invoices and quotes, with source
row and batch references. The Overview shows their **quantity x unit price** as a separate
purple **Historical Orders** series and a **Historical Order Value** monthly column.
Select the historical report year (for example 2025) and **Full Year** to see all months.
Historical years and months default to the original PO received date. Selecting **PO Line Due Date**
uses the original due-date year and month instead. Invoice/payment timing options retain historical
received-date timing: no historical invoice or payment date is inferred. The source
received date and due date are both shown in historical detail. Workbook reporting years
are reference metadata only in Finance; they do not override date-based period selection.
For example, an order received in December 2024 and due in February 2025 appears in
2024 under **PO Received Date** and 2025 under **PO Line Due Date**. Crystal Ball
always counts order lines by due-date year; stored annual summaries retain their saved year.

Historical values are not added to actual revenue, net, margins, collections, receivables,
tax reserves, order/payment timing estimates or scenario forecasts. No invoices or paid
dates are inferred. Original worksheet totals are retained for reconciliation, but do not
override unit-price calculations when they disagree. Unpriced lines stay unpriced.
Crystal Ball uses these prices for its order-history revenue, behind real invoice prices
but ahead of current quote estimates. Restart after source updates, then refresh both screens.

Switch among **Expenses**, **Revenue**, **Receivables** and **Historical Orders**:

- Expenses group by Category or Supplier; both breakdowns reconcile to recorded costs.
- Revenue groups by Customer and follows the overview's selected Revenue Timing basis.
  The basis and billed/planned values are identified in detail and CSV exports.
- Receivables group by Customer or Aging. Yearless monthly columns are intentionally
  blank because these invoices can span several years.
- Historical Orders group by Customer, with clearly labeled historical source detail,
  PO navigation and CSV exports. Their values stay separate in Overview/Projection exports.
- A top-eight ranking chart accompanies the full group table. Select a group to filter
  detail; **Show All Detail** removes that filter.
- Double-click a detail row or select **Open Source Record** to open its saved PO, purchase
  or invoice. Existing unsaved source edits are protected by the source screen's guard.

**Export Current Tab** exports the selected-period overview, selected breakdown detail
(including a selected group), or monthly projection. CSV uses UTF-8 with BOM and protects
formula-like text while retaining negative numeric net amounts.
Overview exports explicitly identify the timing basis and distinguish timing values from
actual revenue. Monthly chart/table drill-down in a timing view opens matching revenue detail.

## Projections

The initial **Base Plan** is seeded once on a new database with placeholder budgets, all set
to $0 so you can enter your own amounts:

| Budget | Basis | Category |
|---|---|---|
| Website | Annual | OFFICE |
| Email | Monthly | OFFICE |
| Software | Monthly | OFFICE |
| Rent | Monthly | RENTS |
| Salary | Monthly | PAYROLL |
| Employee | Hourly | PAYROLL |

The flat reserve starts at **40%**. Additional monthly revenue, variable purchases and
one-time adjustments start at zero. No Finance workbook transactions or linked formulas are
imported.
Initial seeding requires the canonical OFFICE, RENTS and PAYROLL expense categories.

- Scenario year is independent of report year. **Forecast Starts** defaults to the month
  after today; **All Actual** turns off forecast periods.
- Months before the cutoff use recorded actual costs only, with no budget added.
- Forecast months include already recorded invoices/purchases, remaining priced
  scheduled releases, recurring overhead and explicit additive planning adjustments.
- **Category budgets are envelopes:** recorded costs in a forecast month consume that
  category's budget; only the positive remaining overhead is added. This avoids counting
  recorded overhead twice. Extra purchases and anticipated revenue are additive.
- Budget basis can be Monthly, Annual (amount / 12) or Hourly
  (rate x hours/week x weeks/month). The workbook's four-week assumption is editable.
  Optional dates include each overlapping full month, without daily proration.
- Scheduled value uses remaining ordered quantity after invoices, priced from the latest
  saved invoice or an exact-quantity matching quote. Closed/fully invoiced lines do not
  appear. Blanket balances, unpriced work, unknown/invalid due dates, other years and
  dates before the forecast start are excluded with visible treatment in the pipeline.
  Overdue work is **not silently shifted** into the forecast. Scheduled due dates are
  estimates, not committed revenue.
- The chart marks forecast bars with outlines and a cutoff. The table separates scheduled
  revenue, additional revenue, purchases and remaining overhead.
- Reserve = `max(year-end net, 0) x reserve percent`; a loss never implies a refund.
  This is a flat planning estimate, **not a tax calculation**. Progressive brackets,
  tax filing rules and actual tax payments are not implemented.
- Use **Preview Changes** to recalculate without saving. **Save Scenario** persists
  assumptions; **New Scenario** makes an independent copy with new item identities.
  Switching scenarios, making a new one or closing the suite asks the shared Save? question
  (`qms_common.unsaved_changes`: Yes saves first, No discards, Cancel stays) when there are
  unsaved assumptions.
  Source actuals are refreshed on return to Finance.

## Storage and recovery

Finance owns `finance_scenarios`, `finance_budget_items` and `finance_adjustments`.
Amounts are stored as decimal text; budgets reference Expense Tracker category UUIDs.
Saves check the scenario's `updated_at` version and replace its child rows in the same
transaction. If another workstation saved first, refresh before reapplying your edits.
A new copy starts without a saved version.

All three tables are included in readable JSON recovery exports. Restore loads expense
categories before budget references and does not preseed conflicting planning IDs.
Older snapshots without Finance seed the initial plan on first use.

See [ADR 0018](../../docs/adr/0018-finance-management-reporting-and-planning.md) for ownership
and reporting decisions.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest .\packages\finance\tests -q
```

Tests use temporary databases and synthetic records, including real Tk screens, scenario
saves, source navigation, forecast exclusions, budget envelopes, aging boundaries, exports
and recovery round-trips. GUI tests require a display.
