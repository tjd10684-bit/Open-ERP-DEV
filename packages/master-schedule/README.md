# Master Schedule

One row per purchase order line plus its internal component jobs, tracking each order through
production, delivery, invoice and payment. It replaces the `2026 MASTER SCHEDULE.xlsx` workbook. Nothing on the
schedule is typed in twice:

| Column | Comes from |
|---|---|
| Due, Customer, Part #, Rev, PO #, Qty | PO Builder line |
| Inv'd, Invoice, Inv Date, Terms | Invoice Builder (latest invoice shown, `(+n)` if the line was invoiced in parts) |
| Inv Due | Invoice date + the day count in the terms (`NET30` → +30 days; "Due on Receipt"/COD → same day; `?` if the terms carry no day count). Prefixed `!` when past due and unpaid |
| Unit $ / Total $ | Latest invoice's price each, else the saved PO unit price, else the exact-quantity quote price, else blank |
| Production / Traveler | Board progress, with an OUT OF SYNC warning for mismatched travelers |
| Billing / Payment | NOT INVOICED, PARTIAL, INVOICED or PAID, from saved invoices; INTERNAL for component jobs |
| Assembly / Order Line | The component's originating order line, assembly and immediate parent |
| Components (info) | Completed descendant jobs plus received purchased requirements; informational only |
| Comment | Typed on the schedule |

Customer terms used for planning prefer the PO's permanent Contact Registry customer link,
falling back to a case-insensitive name match only when that link has no matching customer.
A linked customer's blank terms remain blank rather than borrowing another customer's terms.

## Agent API

The optional Agent API lets a paired assistant query saved jobs and production
schedule data from the database already open in Open ERP. Open **Master Schedule** once, then
choose **Database > Agent API...** and confirm the displayed database is the intended training
snapshot. The API does not verify that a database is a snapshot; do not enable it for a live
database.

**Database > Start Assistant** can launch a separately installed compatible assistant and
pass the endpoint and one-time pairing code in its environment. Choose the trusted program
on first use, or change it with **Database > Assistant Program...**; the choice is per PC.
No assistant program or model subscription is bundled with Open ERP.

Open ERP starts a temporary listener on this computer only. Pair one client with the one-time
code shown in the API window. The client can filter by customer, part, revision, work center,
status and due date, or group counts by status. It can also read a part's saved Part Builder
steps and bar/plate stock sizing (requires Part Builder permission), loaded through Part
Builder's own loader without prices, charges or costs. Results follow Master Schedule's existing
production status rules and omit prices, invoice/payment details, employee/pay data, comments and
document paths. Component jobs require Job Traveler permission. Queries use the existing
schedule store through the application API in connected mode or a read-only SQLite connection
in standalone mode. Assistant queries do not run schema setup or migrations.
Open Master Schedule first so its normal workflow has prepared the schedule tables.

The read-only `blankets.query` capability reconciles saved blanket and release
quantities, including closed releases, with Master Schedule's existing
calculation. It returns invoiced quantities, not prices or invoice amounts.
Its results are not an independent check against customer documents or unsaved
screen changes; retrieve all indicated pages and heed any warnings.

The read-only `orders.materials` capability lists saved PO lines, including
closed lines, and the stock and material purchase steps from the matching
current Part Builder revision. It requires PO Builder and Part Builder access.
It can return McMaster-Carr catalog references from a purchase step or its
following note. It does not show actual material consumption or change the PO.

The read-only `records.timestamps` capability searches saved creation, update and other event
times for supported records, including parts, quotes, invoices, POs and jobs. Each source requires
its module permission. Time Tracker returns only the signed-in employee's sessions unless they
have administrator permission; employee names and session times are included, but session notes
and pay are not. Employee Registry records and inspection workbooks are not searched. Timestamps
are not a complete edit history. Queries do not initialize missing module tables.

Edgar can also request **Open in Part Builder** for an exact build it just read. The navigation is
run on Open ERP's UI thread and uses Part Builder's existing `open_part_for` flow. Edgar asks for
tool approval, and Part Builder still asks before discarding unsaved changes. This only changes
the visible screen; it does not edit the part. Part Builder permission is required.

Edgar can also **propose a build-step edit** (description, Op Type, Total Min. or work-center
override of an existing step). The API checks the request against the saved build and the step's
current Op Type and description, then on the UI thread opens the build through the same flow,
selects the step and shows Part Builder's normal Edit Build Step dialog filled in with the
proposal. The person can adjust or cancel it. The API never writes to the database: an accepted
edit stays as unsaved work until the person clicks **Save**, which runs Part Builder's usual
validation and edit-version conflict check. Prices and line charges cannot be proposed, and steps
cannot be added, removed or moved. Open ERP waits up to 10 minutes for the review.

Edgar can also **add open PO lines to this week's Material Planner plan** ("YYYY-WW Material
List", created if needed; Material Planner permission). Lines are built like **Add from PO**, with
max cut and bar length from each part's Part Builder bar stock entry, and the plan is saved
directly after the person approves in chat. Nothing is saved if any line is missing, closed or
ambiguous, or if Material Planner has unsaved changes to that plan.
Explicit blanket POs and legacy Standard lines marked BLANKET are excluded, as they are
from ordered-together queries. Release lines remain eligible.

For email drafting, the API can **look up Contact Registry emails and phone numbers** (Contact
Registry permission; addresses are omitted) and **show a saved quote or invoice PDF**: it finds
the newest saved PDF in the customer's QUOTES or INVOICES folder and selects it in File Explorer
(Quote Builder or Invoicing permission). This returns the PDF's path and creates nothing. Open ERP
does not send email.

The `contacts.identities` mode reads company names, codes and status without
contact people, email or phone. Edgar uses it, with Contact Registry permission,
before customer-filtered searches. Unique exact names or codes can be used
automatically; close or ambiguous matches need confirmation. Historical
records can still use a different saved customer name.

To show where an answer lives, Edgar can also **switch the window to a module**, through the
same `open_module` path the sidebar uses. The API offers only sidebar modules the signed-in
employee can use, never Employee Registry, and the module's own permission is checked again. It
opens no record and changes nothing; unsaved work in other modules stays on screen.

Edgar can also **open a saved PO, quote or invoice** in its builder, or a customer PO line in Job
Builder, through the same helpers the To Do window and Master Schedule drill-downs use. The API
resolves the number read-only and rejects ambiguous matches with the choices; the builder's
permission is checked and it still asks before discarding unsaved work. Nothing is changed.

Edgar can also **list and open the files in a saved record's document folder**: a Part Builder
build, customer PO, job or Contact Registry company (`documents.list` and `documents.open`; that
builder's permission). Open ERP finds the record's existing folder with the same lookup the
Documents window uses and never creates one. A listing returns names, dates and sizes, not
contents; subfolders that belong to another record, such as a part revision's job folders, are
named instead of listed. Opening a listed file runs `open_file`, as a double-click in the
Documents window does, so the computer's default program for that type opens it. Only document
types are allowed (PDFs, Office and OpenDocument files, text and CSV, pictures, saved emails, and
Part Builder's drawing, CNC program and inspection plan types); programs, scripts, shortcuts,
hidden or temporary files, and paths outside the record's own folder are refused. Edgar asks for
approval of each file.

For forecasting questions, Edgar can find **parts ordered together**: groups of one customer's parts
that recur on the same PO (or are due the same day) at least a few times within recent years,
computed read-only by `crystal_ball.ordered_together`. He can then **show a list of parts in Crystal
Ball**, using the same Projections filter as Master Schedule's Show in Crystal Ball; the banner says
"From Edgar" and Clear Filter restores the previous view. He can also **read Crystal Ball numbers**
(`crystal_ball.parts`): the Projections row values for up to 50 parts (stock and when it was counted,
yearly quantities, average, pace, delta, short and order cadence), read-only and computed with
Crystal Ball's own `PartRecord` math. Prices and revenue are left out. All three need Crystal Ball
permission. To keep ordered-together searches bounded, a search is limited to 500,000 candidate
combinations and 100,000 distinct candidate groups per customer; overly broad searches return an
error, so narrow by customer or use `pairs_only`.

Open ERP's pre-close cleanup stops the API, revokes pairing access and cancels pending navigation
before destroying the window. This applies to normal exit, update exit and idle timeout; cancelling
a normal close leaves the API running.
Queued UI actions wait for any modal editor to close, without changing the record underneath it;
the request still has its normal timeout.

The pairing expires after 10 minutes, the paired session after 30 minutes idle, and closing or
stopping the API revokes access. This local API and Open ERP's module permissions are not an
OS-level security boundary: other software running as the same Windows user can access files and
process memory. Query results are sent to the client's selected AI model. The protocol and
client library are documented in the separate Open ERP Agent SDK repository.

Search matches linked invoice numbers as well as part, PO, customer, comment and status.
It matches any invoice on a line, not just the latest displayed invoice. Customer,
production and billing filters still apply; enable **Show closed** to find closed lines.

On the **Schedule** tab, **By Job** starts with the usual flat list. Switch to **By PO** to
see one expandable row per purchase order, with its numbered lines underneath. The PO's **Next due**
is the earliest dated line still awaiting delivery (not a blanket balance); **lines complete**
counts production-complete, delivered and closed lines, independent of billing. These summaries
cover the entire PO even when filters hide some lines. The PO heading uses the highest-priority
line color from **By Job**: for example, one overdue line makes the heading red even if the
other lines have been delivered. Each line keeps its own color. Search opens matching orders. Use
**Expand All** or **Collapse All** to change the level of detail. Select a line for its usual
actions, or select the PO heading to open the order or its folder. Switching views keeps the
filters and selected line; it doesn't create jobs or change dates, statuses or prices. PO headings
show each linked invoice number once (newest first). **Billing** shows PAID only if every line
is fully billed and paid, INVOICED if all are fully billed but payment is outstanding, PARTIAL
if only some of the order is billed, and NOT INVOICED if none is billed. Use **Open... > Review
Invoice...** on the PO heading to inspect a linked invoice.

Assemblies expand as **PO > ordered assembly > component > nested component**. By Job shows
the same component jobs as independent rows with assembly/order-line context. A component
search retains its ancestors in By PO, but not unrelated siblings; Calendar and Board show
only matching jobs. Sorting stays within sibling groups, and Expand All / Collapse All work
at every level. Refresh and view switching retain job selection and expansion.

Internal components are never extra customer lines: prices stay blank, PO progress and
financial/blanket totals exclude them, and invoice/payment/close/reopen actions remain on the
assembly PO line. A complete component is finished for overdue coloring; closing its order
line hides its components too. Component dates appear on the production calendar, not as
projected invoices. Component Part Builder, Job Builder, folder and document actions use
that component's identity. Readiness does not block assembly production.

In Qt, right-click a **By Job** row, a line or component under **By PO**, or a **Blankets**
row and choose **Open in Part Builder...**. This needs Part Builder access. It opens the
clicked revision, not the whole order. Use **Back** to return to Master Schedule.

Drag a column heading onto another heading to change the order. The drop hint says **before**
or **after**; hold near either edge to scroll to off-screen columns. Click a heading to sort, or
drag its divider to resize as before. **PO / Line** stays first in **By PO**. By Job and By PO
remember separate column orders for your Windows account on this computer; **Reset Column
Order** restores just the current view.

To check stock and demand, Ctrl-click individual lines (or Shift-click a range) in either
schedule view, then right-click a selected line and choose **Show in Crystal Ball**.
Right-click a single **By PO** heading to include the whole order, even lines hidden by filters.
Right-clicking a selected line uses only the selected lines, not intervening PO headings.
Crystal Ball opens Projections for the exact
customer, part number and revision of each selection, with all of each part's order history.
Use **Clear Schedule Filter** there to return to the normal list. This shortcut requires
Crystal Ball access in the main app; it does not reserve stock or change any order.

## Shop Board

In Qt, open **Planning & Reports > Shop Board** directly. The board and Master Schedule use
the same permissions and production data, with independent filters. In Tk, Board remains a
Master Schedule tab.

Click a Qt card to slide its route, comment, documents and history in beside the board.
The board scrolls only as far as needed to keep that column in view. Dragging a card
does not open the panel or switch it to another card. Press **Esc** or use the close
button to give the columns the full width again.

In API mode (the default; `OPEN_ERP_API=0` turns it off), the board snapshot, route review, production progress, history,
work-center setup and machine-capacity changes run through the authenticated application API;
the server rechecks board versions and source routes before writes. Qt also uses the API
for [card documents](#documents-and-shop-floor-display), without a shared drive.

**Board** is an operation-aware Kanban view: one card per open Standard/Release PO line
and manufactured component job. Component jobs finish at Complete, never Invoiced or Delivered.
Closed lines and Blanket commitments are excluded. Search, customer and schedule-status filters
apply to the board and its load totals. Default columns are **New, Material, Saw,
Lathe, Mill, Outsource, Inspection, Complete, Invoiced, Delivered**. **Add Work Center...** inserts an
additional center before Complete; it does not change saved routes or operation types.
These are persisted columns. **Paid** is reserved for Qt's always-visible view after Delivered; it
contains only Delivered cards whose full invoice coverage is paid, without changing their saved
board location, and cannot be added as a work center. Qt closes a line after 60 days in Paid (see
**Automatic close** below), which removes its card.

Cards show customer, PO/release, part/revision, full ordered quantity, due date, current
operation, next station and progress. Prices do not appear on cards or the board summary.
The Schedule's production status follows board progress. New (including a newly created
job) means no operations have been performed; leaving New means IN PROCESS. Finishing every
operation means COMPLETE. Explicitly moving the finished lot to Delivered means DELIVERED.
Creating an invoice or recording payment never moves a card or changes production status.
Moves never create invoices, record payment, close a PO line or change a traveler.
The Tk board hides Delivered cards unless **Show delivered** is checked. Qt always shows Delivered
and Paid; clearing payment returns a card to Delivered on the next board refresh.

Use **Invoiced** to distinguish billed lots awaiting delivery. Production remains COMPLETE
until the lot moves to Delivered. Moving directly from Complete to Delivered is also allowed.
Both moves require a frozen, unchanged, finished route and saved invoices linked to this
exact PO line covering its full ordered quantity. Several partial invoices may supply the
coverage; one partially billed lot is not eligible. Coverage is checked again inside the move's
write transaction, even if invoices changed since the card was displayed. Both board views show
an invoice-coverage message; a finished, eligible card has a delivery-ready indication.
Invoice PDFs do not have to be generated for a saved invoice to count.

Existing Not Started/Shipped columns and card locations migrate to New/Delivered without
resetting steps, estimates or history. Old recovery exports receive the same conversion.
Historical event descriptions retain their original wording. A conflicting custom column named
New, Invoiced or Delivered reports an explicit migration error rather than merging columns.
Existing boards gain Invoiced before Delivered. Upgrade all clients sharing a workspace
together so older clients do not mistake it for a work center (see [ADR 0026](../../docs/adr/0026-invoiced-board-column.md)).

### Automatic routing and optional review

Work-center headings and each card's integrated **part number / revision header** use
matching destination colors, including on the Shop-floor Display. The header indicates the
operation after the current one (Complete after the final operation); finished cards use
their current column color. There is no separate Next line. Colors remain consistent in
light/dark themes and when selected; custom work centers receive stable colors too.
Invoice status appears on cards only after every operation is finished and the card is in
Complete or Invoiced. Selected-card invoice details and delivery safeguards remain available.

Complete routes can move immediately, without a separate review confirmation. A single saved traveler supplies its frozen operation
order, otherwise the linked Part Build supplies a provisional planning route. Note-only and
charge-only rows are not check-off operations; operation numbers retain their source positions.
Use **Review Route...** to correct missing values or override an estimate: edit with **Apply to
Operation**, then **Save Reviewed Route**. Suggested centers use the Part Build operation's
**Work Center Override**, otherwise the type's saved default from **Manage Operation Rates >
Work Center...**. Blank defaults require an explicit center; types without saved settings
use the standard suggestions. Build overrides apply only to a matching traveler/build
sequence; reconcile mismatched routes before review. Defaults and per-operation overrides
are work-center **types**, not individual machines. Loads aggregate by type; machine capacity is configured
separately below, and types with several machines support optional per-operation machine assignment.
Changing a type default does not move or
invalidate reviewed routes; changing a build override requires explicit re-review. A review
of an unchanged route starts with its frozen centers, including PO-line-only overrides.
Existing positive build minutes are used when the operation sequence matches the
traveler. Zero/undefined times use the operation type's **Default Routing Min/Piece**,
editable alongside its work center through **Manage Operation Rates > Work Center...**.
Existing Inspection types initially default to **1 minute per piece** and other types to **0**,
including Material and Material Certs (even when Material Certs uses the Inspection center).
You can change these defaults, including setting Inspection to zero. This planning-only
setting does not change standard times or costs. Unmatched traveler/build sequences remain
unknown, not guessed.
Missing/invalid centers, blank estimates and source conflicts block movement until corrected.
The first successful move freezes the complete route and records an **Auto route** history
event in the same transaction. Merely viewing the board does not freeze routes. Existing
frozen routes, manual overrides and progress are retained; they are not replaced with defaults.

- **Start / Finish & Move Next** first places a New or relocated card at its first
  unfinished operation. At that work center, the next click finishes that operation and
  moves to the next center. Saw -> Lathe -> Mill -> Lathe remains four distinct operations;
  consecutive operations at one center advance without moving columns.
- **Finish through...** explicitly confirms several already-performed operations together.
  The dialog lists the remaining operations by Op number, work center and operation; click
  the one the card moves to (or **Complete**) and confirm. Everything before it is finished.
- **Move Only...** changes physical location without finishing work. Dragging to the next
  center asks **Yes** to finish, **No** to relocate only, or **Cancel**. An unexpected drop
  offers relocation only. Unfinished work cannot be moved into Complete, Invoiced or Delivered.
  Invoiced and Delivered also require full invoice coverage. A card with completed operations cannot
  return to New without reopening those operations or explicitly resetting its route.
- **Reopen Last Operation** corrects an accidental check-off and returns to that operation's
  work center. Finish actions, moves and route resets are timestamped in **History...**.
  No employee sign-off, timers, measured actual hours or mandatory notes are required.

Routes and progress live in separate `shop_board_*` tables, keyed by stable PO-line UUIDs,
without cascading PO-line foreign keys. Ordinary PO saves keep progress intact. Changed
quantity/identity/operation sources block advancement and explicitly request route review.
Creating a traveler after provisional planning also requires review. Re-review resets progress
only after confirmation; previous events remain in history. Multiple jobs/travelers for one
line are flagged rather than silently choosing a shop run. This first board tracks the entire
ordered lot: it does not split partial batches.

### Estimated load

Each column separates **Here** (the current unfinished operation on a card physically there)
from **Upcoming** (all its other unfinished operations at that center). Load is frozen
minutes/piece times full ordered quantity. A return visit to the lathe counts as upcoming
until reached. Completing an operation removes its estimate; moving a card alone does not.
Hours are not capacity utilization, a dated arrival forecast or partial-completion measurement.
Complete source routes contribute estimates before their first move; afterward their estimates
are frozen. Unknown or blocked/source-changed routes are marked **?**, not counted as
zero. Cards without operations are separately flagged for review. Load totals include all
filtered open cards, including hidden Delivered cards, so hiding a column's cards cannot erase
outstanding work.

### Machine capacity

Open **Machine Capacity...** on the Board to add or edit a named machine, its work-center
type, available hours per day (0 through 24, including fractional hours) and working weekdays.
**New** starts another machine; selecting a row loads it for editing. **Save Machine** saves
immediately. It is also the shared machine registry used by Tooling Library.
**Remove Machine...** confirms removal without changing routes or progress, but refuses
machines still referenced by tooling assemblies. Keep their availability at zero or remove
those references first.
Machine names and former-name aliases are unique ignoring case/outer spaces. Renaming keeps
the machine's UUID, existing assignments and tooling links. Add new work-center types through **Add Work Center...**.
Zero hours disables a machine's available capacity without deleting it; positive hours require
at least one working day.
Tooling-only names migrate to unclassified machines with zero hours and no working days.
The table labels them `(unclassified)`; choose a work-center type, hours and weekdays to
configure capacity. A blank type requires zero hours and contributes to no work-center total.
Machine names never become work-center types automatically.

The dialog shows each machine's recurring hours/week. Board columns and the shop-floor display
show their type's **capacity today** and **hours/week**, summed across configured machines.
Two 8-hour mills working Monday-Friday provide 16 hours on a working day and 80 hours/week;
different working weekdays are counted individually. No machines means **not configured**,
not zero capacity. Capacity is shop-wide and is not reduced by customer/card filters; queued
workload remains filtered. Today uses this computer's local date, updated on board Refresh.

This is available machine time, not an enforced booking limit, measured utilization or a
promise that all queued hours fit this week. Current/upcoming job load has no scheduled date
range. There is no automatic scheduling,
downtime/holiday override, labor/staffing constraint or setup-time allocation in this version.
Machine settings do not alter operation prices, estimates, routes or financial records.
Read-only Board mode disables capacity editing; the display has no editing controls.
Master Schedule schema v6 introduced machine capacity and assignments. Shared identity now
also preserves former-name aliases and tooling `machine_id` links. SQLite/JSON recovery keeps
these IDs; current exports require the machine/alias table pair, while old name-only tooling
exports link exact names or create unclassified zero-capacity machines. Older exports without
machines or assignments remain supported.

Each work-center column also has a **queue / week capacity** bar on both Board views:
green below 80%, amber from 80% through 100%, and red above 100%. It compares all known
Here + Upcoming hours with the type's recurring weekly capacity, including repeat visits.
The bar stops at full width but the percentage can exceed 100%. Unknown operations show
an "at least" percentage and never receive a green indication; unconfigured capacity is
explicitly labeled, and configured zero capacity warns when queued hours exist.
This is filtered backlog versus one week's capacity, not dated utilization.
Unknown hours are not treated as zero available work.

### Machine assignments

Only work-center types with **two or more** machines show machine controls; a type with one
machine implicitly uses it, so single-machine shops see no change. For multi-machine types:

- Right-click a card: **Op N Machine** picks the machine for the current operation (or
  **Any machine (unassigned)**); **Assign Machines...** sets every unfinished operation.
- **Review Route** has a Machine column; the picker appears when the chosen work center has
  several machines and resets to **(any)** if the work center changes.
- Cards show **Machine:** for their current operation.
- Under the type's queue / week bar, each machine gets a smaller bar with the same colors and
  thresholds against its own weekly hours, plus an **Unassigned** hours line.

Assigning machines does not reset progress or move the card; it bumps the card version and
records an **Assign machine** history event. Finished operations cannot be reassigned. An
unreviewed complete route is frozen (as **Auto route**) by the first assignment. Re-reviewing
a route saves the dialog's machine choices. Assignments are stored in
`shop_board_assignments(line_id, position, machine_id)`, a separate table so older clients
keep saving routes; removing a machine, or moving it to another type, unassigns its operations.
Stale or wrong-type assignments are ignored on display and rejected by recovery validation.
Assignment is a planning choice, not a dated booking or automatic schedule.

### Documents and shop-floor display

In Qt, select a card for the drawings, travelers, PO attachments and other saved PDFs your
role can read. **Drawing** and **Traveler** open the first matching file; the right-click
shortcuts do the same. Double-click a file to open that one instead. A drawing does not
require a traveler. The API checks the saved PO line or manufactured component, including
its revision, and separates jobs even when two lines order the same part on one PO.
The board opens a verified viewing copy. If a PDF has changed, use **Reload** in Documents;
if the card has changed, refresh the board. Document errors do not hide card history.

In Tk, **Documents...** (or double-click a card) gathers existing part/revision PDFs lazily using the
shared document discovery helpers. Drawings come first, then travelers, then PO attachments.
Missing drawing/traveler evidence and shared discovery warnings are shown. Open individual
files in the OS viewer; this window does not generate or delete documents or scan folders
while loading the board. Non-PDF files remain available through the existing record folders.

**Read-only** disables board mutations and Job Builder navigation. **Shop-floor Display...**
opens a separate large-text, price-free window with manual Refresh, horizontal/vertical
scrolling, an optional single-work-center filter and full screen (Esc to exit). It follows
the Board's current filters and refreshes with it. There is no background polling.
Read-only is a presentation mode, not permissions or a multi-user database solution: the
existing single-writer/Drive-sync and idle-session rules still apply.

Routes, custom columns, completion, locations and history are included in recovery JSON.
Older exports without board tables restore with default columns and no reviewed progress.

### Refresh behavior

Schedule pricing and customer terms are read on the schedule connection rather than opening
a customer connection per name. Board refreshes batch route/card reads in bounded groups,
and load machine capacity in the same transaction. Search, filters and tab changes reuse
the current board snapshot without database reads. Use **Refresh** to see outside edits;
board actions refresh afterward and still check live source/version data before writing.
Snapshots are screen-local, not a persistent cache or a replacement for Drive-sync rules.

## Calendar

The **Calendar** tab is a Sunday-first monthly view with **PO Due**, **Invoice Due** and
**Quotes** modes. It starts with the same schedule rows, using their PO-line due dates.
Previous/next month and Today navigate without changing orders or quotes.
Search, Customer, Production and Billing apply to Schedule and the PO/invoice calendars.
Show closed applies normally to PO Due; Invoice Due also includes closed lines whose
linked invoices are all paid, even with Show closed off.

In the PO/invoice modes, each day shows **only PO/release numbers**, once per order identity and distinct due
date. Multiple parts due that day share one entry; different due dates show the same PO
on their respective days. Orders with identical printed numbers remain separate using
their UUIDs, and release references retain their numbered suffixes.

Hover an entry for customer, due date, part/revision, quantities and line statuses.
The details reflect the currently filtered lines, not hidden lines. Colors use the
existing schedule rules, with the most urgent matching line taking priority and
traveler mismatch warnings taking precedence. Scroll within a crowded day to reach
all POs; scrollbars appear only when needed. Missing/invalid dates are grouped in an
**Undated / invalid due dates** area instead of silently disappearing.

Right-click a single-line entry for the normal schedule actions. Multi-line groups
offer **Open in PO Builder...** and **Review Invoice...** directly and a submenu for each part/line, containing
the same builder, folder, document, status/comment and close/reopen actions as Schedule.
Line-specific actions always target the chosen line, not an arbitrary member of the PO.
Cross-module builder actions require the master front end, as on Schedule.
**Review Invoice...** opens the linked invoice directly, or offers a chooser when several
distinct invoices are linked (an invoice shared by multiple lines appears only once).
In **PO Due**, it uses invoices linked to the visible grouped lines. In **Invoice Due**,
it uses only actual invoices represented on the clicked date; projected-only entries
disable the action. Individual line submenus retain their normal invoice actions.
PO due dates are read-only here; change them in PO Builder.

### PO Due / Invoice Due / Quotes

Use the **PO Due / Invoice Due / Quotes** pill toggle beside Today, matching Schedule's
By Job / By PO control. Click a segment, or focus it and use Left/Right to move between
segments; Space cycles through them.

**PO Due** retains the original calendar. **Invoice Due** places actual invoices using
their saved invoice date plus their saved payment terms. Multiple invoices on a PO can
appear on separate dates; entries still show only the PO/release number, and hover
identifies invoice numbers, quantities, dates and paid/unpaid state. Paid invoices remain
available on their original invoice due dates, subject to the filters above.
Closed paid entries hidden from the schedule table offer direct PO/invoice access and
**Show in Schedule...**, which explicitly enables Show closed and selects the line for
the normal schedule actions. Opening their context menu alone does not change filters.

Uninvoiced quantities on open Standard/Release lines are shown on a **projected invoice
due date**: PO-line due date plus the customer's Default Terms from Contact Registry
(the same name lookup Invoice Builder uses). Missing/unrecognized terms use **NET30**.
The hover explicitly labels projections, the original PO due date, terms used and any
NET30 fallback. Partial deliveries show actual invoices plus only the uninvoiced balance
as a projection; closed lines and parent blanket balances are never projected.
These are estimates, not saved invoices, receivables or changes to payment terms.
Unknown actual invoice dates/terms remain undated; they are not given guessed terms.

Today's date has a highlighted header. PO Due and the schedule table retain their existing
colors. Invoice Due uses **dark green for all-paid, closed groups**, **bright green for
all-paid groups**, **bright red for overdue unpaid entries**, and **orange for unpaid
entries due today through five days from today**, including projections. Unpaid entries
more than five days out retain their existing colors. In mixed groups, unpaid urgency
takes precedence over paid entries; a projection never counts as paid. Traveler
out-of-sync warnings retain first priority (bright red), with explicit hover details.
The same distinctions are supported in both light and dark themes.

### Quote follow-ups

**Quotes** displays each open, sent quote on its **next reminder date**, including future
reminders that are not yet visible in the Quotes tab's default Needs follow-up filter.
Won, Lost, No response and unsent quotes are excluded. Entries show quote numbers; duplicate
numbers remain separate by quote ID. Missing/invalid reminder dates appear in the undated
area rather than being dropped.

Hover for customer, parts, salesperson, sent date and reminder details. Colors match the
Quotes tab: red for late reminders, amber for today through three days ahead, and normal text
for later reminders. Right-click for **Follow-up...** and, when the host permits it,
**Open in Quote Builder...**. Saving a follow-up refreshes both views: rescheduling moves the
entry and closing the quote removes it. Refresh also reloads the reminder list.

The shared **Search** and **Customer** filters apply; Production, Billing and Show closed do
not hide or include quote reminders. Quote-only customers are available in Customer. Search
suggestions use quote number, customer, parts and salesperson; choosing one stays on Calendar
and moves to its reminder month. The footer shows matching open follow-ups and reminders due,
not production totals.

Salesperson visibility matches the Quotes tab, including customer choices and search
suggestions. The restricted Shop Floor calendar has no Quotes segment and does not load quotes.

## Linked blankets and releases

**Order Type** and **Parent Blanket** identify Standard orders, Blanket commitments and linked
Release orders independently of production status. A parent Blanket displays BLANKET and
cannot be delivered or invoiced; perform production and billing on its Releases.
PO references distinguish the parent (`78051 - Blanket`) and permanently numbered releases
(`78051-R01`, `78051-R02`, etc.). Search, sorting and actions use these readable references;
record/line UUIDs still drive links and the customer's original PO number is retained.
The Blankets tab shows committed, released and remaining quantities by parent and part/revision:
`remaining = total commitment - all linked releases`. Closed Release history still consumes
the commitment. Parent open value uses only remaining commitment quantity, avoiding counting
the released quantity twice.

Existing manual BLANKET balance rows remain supported without automatic conversion or guessed
links. Their quantities mean remaining balance, unlike the total quantities on new explicit
Blanket orders. See [PO Builder](../po-builder/README.md) for entry and validation rules.

## Status

Production is **NEW**, **IN PROCESS**, **COMPLETE** or **DELIVERED**, derived from the
board as described above. **CLOSED** and **BLANKET** retain their special meanings.
Creating a job alone leaves production NEW. A line without saved board progress is NEW,
even if it has an invoice; invoices are not proof of completed operations or physical delivery.
Legacy manual MAT ORDER/OUTSOURCE/COMPLETE notes remain stored but no longer override production.
Use the board to review and record actual progress.

The separate billing field is **NOT INVOICED**, **PARTIAL**, **INVOICED** (full quantity,
at least one invoice unpaid), or **PAID** (full quantity and all linked invoices paid).
Payment does not overwrite production. Prices, receivables and financial projections continue
to use invoice quantities and payment records rather than board location.

Row colors: red = past due and not delivered, or an invoice past due; amber = due within
5 days; bright green = actual unpaid invoice due today through five days from today;
gray = delivered/closed. Red warnings take priority over green, which takes priority
over amber/completed coloring.

Saved jobs/travelers are compared with their current PO headers, part-build links and BOM
structure, including component quantities, dates, traveler headers and purchased requirements.
A mismatch (including a job missing its traveler) takes color priority and adds
**OUT OF SYNC** in **Status / Traveler**. This is a review warning, not a new production
status: production filtering still uses the underlying board status. Lines without a
job are not flagged. Historical duplicates are compared individually; updating one copy
does not hide a remaining mismatched copy.

## Actions

The bottom action bar has **Open...**, **Set Status...**, **Edit Comment...**, **Record Payment...**,
Close Line and Reopen Line. **Open...** groups Part Builder, PO Builder, Job Builder and Invoice
Builder in pipeline order, followed by **Review Invoice...** for an existing invoice. The
right-click menu uses the same order and labels, followed by folders, document gathering and
the remaining actions. Invoices are created only in Invoice Builder; **Open in Invoice
Builder...** is the way to bill a line from the schedule. Cross-module Open choices are
available only in the master front end.

**Open in Job Builder...** opens the selected Standard/Release PO line directly for
read-only review, explicit traveler creation/update and printing, even if it has no job yet.
For a component, it opens the owning assembly review and selects that component in the tree.

- **Open in PO Builder...** opens the exact order represented by the selected schedule row,
  using its internal identity rather than PO number. Releases with the same PO number but
  different due dates therefore open their own order. Blanket commitments and closed orders
  can also be opened for review.
- **Gather Documents...** (right-click or **Open...**) opens the same checklist as Invoice
  Builder, for the selected row's exact customer/part/revision. It offers all saved PDFs in
  that revision's tree, including older job folders, linked inspection PDFs/material
  certificates, related PO and job documents, standard-named saved quote reports, and existing
  standard-named invoice PDFs for invoices billed against the selected PO line. A missing
  invoice PDF is simply omitted, not generated or required. The checklist groups documents
  by category, with invoices last, and excludes system/working temporary files. It deliberately offers the
  revision's historical PDFs too: this action is useful for more than shipping, so choose
  the applicable reports in the checklist. Identical file contents appear once; different
  files sharing a filename remain separate. **Combine and Open...** saves one PDF for review
  and printing, defaulting to `300 FINANCE/DOCUMENT PACKETS`. Originals stay unchanged and
  missing/unreadable attachments are reported. No invoice is saved by gathering.
  Only existing inspection/traveler/quote PDFs can be collected, not unexported reports or
  arbitrary external files. See [Invoice Builder](../invoicing/README.md) for the shared rules.
- **Set Status...** identifies the customer, order type, PO number, line due date, part/revision
  and ordered/invoiced/remaining quantities. Production is controlled by the board, not
  a manual override. Invoices are created in Invoice Builder and payments with **Record
  Payment...**. The legacy BLANKET balance marker can still
  be set or cleared where applicable. Explicit
  Blanket commitments and closed lines cannot use Set Status; linked Releases cannot be
  marked as legacy BLANKET balances.
- **Open in Invoice Builder...** (in the master front end only) switches to Invoice Builder with a new
  invoice started for the line's PO. The line is selected and *Qty to Invoice* is set to what's left.
  Price, date, terms and the invoice PDF are all handled there. Save there and the line becomes
  INVOICED (or PARTIAL) in the billing column; production does not change. Master Schedule
  refreshes when you come back to it.
- **Review Invoice...** (in the master front end only) reopens an invoice already billed on the line,
  even when it's fully invoiced or paid, so you can correct it, e.g. **Edit Price Each...** for a
  blanket price, then Save. If the line is split across invoices, pick which one to open.
- **Open in Part Builder...** (right-click, master front end only) switches to Part Builder. It opens
  the build linked to the PO line, else the newest build for the part and revision (preferring this
  customer's). If the part has never been built, it starts a new build with Customer, Part # and Rev
  filled in, ready for its operations. This is the proper fix for a part with no build method.
- **Edit Comment...**: you can also double-click a row.
- **Record Payment...** records the paid date on one or more of the line's unpaid invoices. This marks the
  whole invoice paid, and Invoice Builder shows the same date (it has its own Mark Paid / Clear Paid).
  The shared customer-payment dialog also accepts an optional method (including Cash) and a
  PDF/image check or remittance. One document/method can apply to several selected invoices;
  all selected invoices update together. Reopen an invoice in Invoice Builder to view or edit
  its payment record. Documents are copied to `300 FINANCE/PAYMENTS/<year>` under the document
  root; date-only payments remain supported.
- **Close Line** (only when production is DELIVERED and billing is PAID): hides the line from the schedule, its totals, and the
  PO pickers in Job Builder and Invoice Builder (a PO disappears there once all its lines are
  closed). **Reopen Line** undoes it (tick *Show closed* to find it). For single-line closes,
  check **Don't show this again this session** and choose Yes to skip later close
  confirmations until Open ERP exits. Choosing No does not turn off confirmations.
- **Automatic close after 60 days in Paid (Qt):** when a full-access user opens or refreshes the
  Qt Shop Board or Master Schedule, open lines that have sat in the board's Paid view for 60 days are closed, as
  if Close Line had been chosen. The count starts on the latest of the final payment date, the
  card's move to Delivered, and the line's last reopening, so a payment backdated more than 60 days
  closes a long-delivered line at the next refresh. The card leaves the board, the Status reads
  Closed, and the card history records "Closed automatically". Reopening restarts the 60 days.
  Shop-floor sign-ins and the Tk client don't run the check, but show the result.
- **Bulk close:** In **By Job**, Ctrl-click individual lines or Shift-click a range, then use
  **Close Selected Lines...**. In **By PO**, right-click the PO heading and choose **Close Eligible
  PO Lines...**. This targets the whole order, including filtered-out lines. Both actions always
  ask once, showing how many will close, stay open, or are already closed, including how many
  hidden lines will close. Only delivered, paid lines are closed; if a confirmed line is no
  longer eligible, nothing is changed.

The summary bar counts open lines only: open (not-yet-invoiced) value, late lines, lines due
in the next 7 days, invoiced-but-not-yet-due dollars, and past-due invoices.

In Tk, `build_content(..., limited=True)` is the Shop Floor view used when the signed-in employee
lacks the full Master Schedule permission: the Schedule, Blankets and Quotes tabs are hidden,
Calendar opens first, the Billing filter, dollar summary and billing right-click actions are
left out, and search filters Calendar/Board instead of switching tabs.

## Quotes tab (Tk)

`quotes_view.QuotesView` (tab order: Schedule, Blankets, **Quotes**, Calendar, Board) lists every
quote that has been sent, from Quote Builder's `FollowUpStore.list_sent()`. Generate Quote starts
a reminder 14 days out; see Quote Builder's README ("Follow-up reminders").

In API mode (the default; `OPEN_ERP_API=0` turns it off), the Quotes tab and quote calendar load sent quotes and edit follow-up
dates and status through the application API. Salesperson filtering remains in the desktop
screen, and the follow-up notepad still uses the local document folder.

- Columns: Quote #, Customer, Part(s), Salesperson, Sent, Next reminder, how late/soon, Status.
  Red = reminder late, amber = due within 3 days, gray = closed. The tab title shows
  `Quotes (N due)` for open quotes whose reminder date has arrived.
- Filters (its own, not the tab-wide ones): Search, **Show** (Needs follow-up by default, All
  open, Won, Lost, No response, All), Salesperson (including "(No salesperson)") and Customer.
  `filter_quotes`, `visible_to` and `when_text` are pure functions.
- **Follow-up...** (button, double-click, Enter, right-click) opens
  `quote_builder.followup_window.open_follow_up`; saving there refreshes the list.
  **Open in Quote Builder...** uses the new `on_open_quote(quote_id)` callback (master front
  end: `module_registry._open_in_quote_builder` -> `QuoteBuilderFrame.open_quote_id`); the button
  is left out when the host provides none, and is hidden for employees without Quote Builder
  access.
- Visibility: with sign-in on, an employee who is not an administrator sees only quotes whose
  salesperson is them (`qms_common.administrator.restricted_to_self`); administrators and a
  database with sign-in off see all, including quotes with no salesperson. Hidden in the Shop
  Floor view.
- Reloads when shown, on Refresh, and with Master Schedule's own Refresh. It reads quotes only;
  nothing here changes the schedule, PO lines or invoices.

## Storage

- `master_schedule_line_notes`: manual status + comment per PO line id (owned here).
- `shop_board_*`: production route, progress, location and history; schedule schema v5
  normalizes endpoint names. No invoice or payment migration is performed.
- `purchase_order_line_closures`: owned by PO Builder; written by Close/Reopen and the Paid
  auto-close. Reopen and auto-close also add `shop_board_events` history rows; the latest
  "Line reopened" row restarts the Paid count.
- `invoices.paid_date`: owned by Invoice Builder; written by Mark Paid.

See [ADR 0015](../../docs/adr/0015-master-schedule-editable-fields-paid-and-closed-lines.md).

## Blankets

The table has a horizontal scrollbar along its bottom edge, so all columns are
accessible with a standard mouse at smaller window sizes.

A blanket is one PO with a line per release plus an open-balance line. The balance line has the
manual status **BLANKET**, set by the workbook import or by hand with Set Status.

- A BLANKET row is drawn in blue. It is never late and never counts as due this week.
- The **Blankets** tab groups the lines by PO + part + rev, the same layout as the old BLANKETS sheet.
  - Columns: blanket qty (released + balance), released, delivered, remaining (open balance minus anything invoiced on it), used %, unit price, remaining value, last release, end date and days left.
  - Colors: red = past its end date, amber = ends within 30 days, gray = used up or closed out (hidden unless *Show used-up blankets* is checked).
- The summary bar shows open-blanket totals while the tab is selected.
- **Stock / Counted / To Make** come from Crystal Ball's hand counts (customer + part + rev, the same matching Crystal Ball uses; `CrystalBallStore.stock_counts`).
  - To Make = open releases (released, not yet delivered) + remaining balance − stock, never below 0.
  - Green rows are physically complete: the shelf covers everything still owed.
  - If one part is on several open blankets, the soonest-ending blanket takes from the count first, and the next one sees only what's left.
  - The header's *From stock* counts only shelf parts that go toward blankets.
  - A blank Stock means the part has never been counted.
  - Counts update when you come back to the tab after counting in Crystal Ball.
  - If the counts can't be read, the summary says *Stock unavailable* instead of treating every part as uncounted.
- *Show on Schedule* (or a double-click) jumps to the balance line.
- *Temporary Traveler...* prints a temporary blanket traveler for the selected open blanket (`blanket_traveler.py`):
  - It reloads the schedule and Crystal Ball counts, then previews blanket total, released, invoiced, open releases, unreleased remaining, total needed, stock (or *Not counted*) and parts to make.
  - *Qty to run* starts at Parts to make and can be changed. Running more than the blanket still needs is allowed; the extra is shown as an overrun.
  - Operations come from the blanket line's linked Part Build (charge-only lines are skipped). A missing or mismatched build stops with a message.
  - The PDF has a TEMPORARY / NOT AN APPROVED JOB banner, write-in rows for the material cert #, qty made and initials, and no QR code.
  - It is saved only to `Downloads\Open ERP - Blanket Travelers` (timestamped, never overwritten). Click its path in the confirmation to open the folder.
  - Nothing is saved to the database: no job, traveler, board card, stock or schedule change.
- *Close Blanket...* finishes the selected blanket PO with one closeout invoice instead of a made-up release (`blanket_closeout.py`). It appears only when Invoice Builder can be opened (the main window passes `on_open_invoice`).
  - The whole PO is closed out at once, with a group per blanket part. `build_closeout_plan` reloads the schedule, then bills each part's unreleased `remaining` as shipped on its open balance line(s), at the fixed blanket PO line price. A part with something to bill and no PO price is refused. Open releases are listed but never billed; they keep their own invoices.
  - A preview (Part #, Rev, Blanket Qty, Released, Bill Now, Price Each, Amount, Total) must be confirmed. `save_closeout` numbers the invoice like any other (`<code><YYMMDD>`) and saves it through `InvoiceStore.save_blanket_closeout` with the printed history rows (part, each release with quantity, still-open flag). Invoice Builder then opens it to print.
  - Each billed balance line also gets its job/traveler tree, including assembly components, in the same transaction. Bill Now is the job quantity; the original blanket commitment stays unchanged. Each billed line needs a saved build matching its part/revision and customer. Changed PO, release, invoice, build or job data invalidates the preview instead of saving stale jobs.
  - In the main suite, inspection workbooks are prepared after the invoice/jobs commit, using the normal traveler workflow. A job can record material and counts while waiting for QC's plan. For file errors, open the saved closeout job and use Update Traveler to retry after correcting setup. Existing measurements are preserved.
  - In Invoice Builder use *Open Closeout Job...* for the selected billed line (or choose one), then print the traveler. Attach material certificates and save reports in Quality Builder; *Gather Documents...* on the closeout invoice collects them through the original PO-line links. Older closeouts can explicitly create missing travelers in Job Builder without another invoice.
  - Nothing left to bill still makes a $0 closeout with no lines, saved as paid, as the record that the blanket was finished.
    It creates no jobs or inspection workbooks.
  - Once only: a closed-out PO is refused a second closeout, the button reads *Open Closeout Invoice*, and PO Builder refuses edits to the blanket, new releases and larger quantities on existing releases.
  - `ScheduleRow.blanket_closed_out` marks its balance lines. `is_closed_out_balance` has no open value, bills as INVOICED (PAID once the closeout is paid) and can be closed only after payment. `BlanketLine.closed_out` makes `remaining` 0, so the blanket shows gray. Finance drops the unreleased remainder and counts the closeout as revenue. `load_rows` reads closeouts only with financial details or invoice quantities, so the agent API's `query_blankets` reports `closed_out`.
- `blanket_lines` / `summarize_blankets` in `schedule_model.py` do the grouping.

Blankets are guaranteed sales, so when the shop has room, run some of the remaining qty to keep work flowing evenly.

Notes schema v2 marks existing imported balance lines (comment starting "Blanket balance") as BLANKET once.

## Layout

- `src/master_schedule/schedule_model.py`: pure status/color/summary logic.
- `src/master_schedule/persistence.py`: the schedule query, note storage and shared board
  connection/transaction boundary.
- `src/master_schedule/board_schema.py`: board/capacity tables and work-center lookup,
  independent of the board and capacity stores.
- `src/master_schedule/board_store.py` / `capacity.py`: route progress and machine capacity;
  both use the shared persistence layer rather than importing each other's stores.
- `src/master_schedule/gui.py`: `MasterScheduleFrame`.
- `src/master_schedule/quotes_view.py`: the Quotes tab (`QuotesView`) and its filter helpers.
- `src/master_schedule/app.py` / `__main__.py`: embedding in the master front end / standalone launch.
