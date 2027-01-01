# Master Front End

Single-window shell for the whole Open ERP suite: a vertical sidebar groups every major module
into four sections, and the rest of the window shows that module's own screens (its horizontal
tabs, if it has any - like Quality Builder's Inspection Plan/Job Info/In Process/Inspection/
Results tabs).

Includes a **View -> Dark Mode** toggle. The choice is saved per workstation (in the local user
config folder), so each location can keep its preferred light/dark setting independently.

Windows 0.6.0 and later open the Qt client. Back up the database and document folder before
updating, and upgrade all PCs sharing inspection workbooks together. Tk is frozen for new
features and remains available for rollback until the cutover is complete.

**Sidebar groups** (see `GROUPS` in [module_registry.py](./src/master_front_end/module_registry.py)):

- **Job Pipeline** — Part Builder, Quote Builder, PO Builder, Job Traveler, Quality Builder,
  Invoicing, in process order. The steps that touch every job, start to finish.
- **Planning & Reports** — Master Schedule, Crystal Ball, Material Planner. Interactive views over jobs already in
  the pipeline, not where jobs get created or edited.
- **Business Operations** — Employee Registry, Time Tracker, Contact Registry, Sales, Expense Tracker, Finance. Shared reference data and
  money, cutting across every job rather than belonging to one.
- **Quality & Tooling** — Metrology Library, Material Library, Tooling Library. Standalone compliance/reference
  systems.

Launches on **Part Builder** by default.

**Ctrl+S** invokes the current editor's normal Save button, including supported
settings dialogs, with its existing validation and prompts. It never saves hidden
modules or the window behind a dialog, and holding the keys does not repeat the
save. Exports and inspection measurement submission remain separate actions.

Employee Registry stores reusable employee names, cell numbers and email addresses. Quote
Builder selects a salesperson from it per quote; Company Profile provides the mailing
address and main phone. Employee records, quote selections and the new-quote default are
included in recovery exports. Time Tracker adds a Sunday-first monthly calendar for multiple
manual work sessions per employee/day, with Clock-style time controls, overnight date splitting,
overlap prevention and daily/weekly/monthly totals. Sessions and unfinished drafts are
recoverable. Payroll calculations and user permissions remain separate work.

## Sales contact documents

This describes the legacy Tk client. Qt uses the [workspace Sales files](../master-qt/README.md)
instead. [Copy and verify](../../docs/postgresql-server.md#copy-legacy-sales-files) old files
before switching; do not keep editing both locations.

**Business Operations > Sales** lists customers from Contact Registry. Select a customer
and **Open Customer Folder** (or double-click / press Enter) to open their Sales folder
in the file manager. Choose any dated/project document there. Opening the folder does not
create or open a default document. **Save As Copy...** can create a Word document from the bundled
[customer contact template](../customer-registry/src/customer_registry/assets/customer-contact-template.docx),
prefilled with the customer name, reference, permanent ID and active contacts when
`Customer Contact Notes.docx` does not exist. Existing documents are left unchanged.

Default location: `Sales\<Customer Name>\Customer Contact Notes.docx` beside the selected
database, independent of the configured Document Folder. Hidden folder tags associate notes
with the customer ID; renaming a customer keeps its existing Sales folder, and duplicate or
Windows-sanitized names get separate numbered folders. Keep the hidden tags when copying
or backing up Sales. Customer folders must stay directly under Sales to be found.

**Save As Copy...** saves `Customer Contact Notes.docx`, including saved edits, to a chosen unused `.docx`
filename and opens it. If no default document exists, it saves a populated template instead.
It never replaces an existing file or changes the default document location. Save editor
changes before making a copy. Refresh reloads customers; Show inactive includes former customers.

Files open through the operating system's `.docx` association (for example Word or LibreOffice),
not automatically in Google Docs. When the database folder is on Google Drive, Sales files
sync with that folder; shared browser editing uses Google Drive / Docs and its permissions.
Open ERP performs no upload, authentication or Google API calls. Converting a Word document
to a native Google Doc creates a separate document; its edits do not flow back into the Word
file opened here. Avoid maintaining competing copies.

The screen stores no sales notes in SQLite and does not enable simultaneous ERP database use.
Sales documents, like other external files, need their own backup; database recovery snapshots
do not include them. `customer-registry` supplies `python-docx`, and the startup self-test exercises
the bundled template as well as opening the Sales screen.

In API mode (the default; `OPEN_ERP_API=0` turns it off), the customer list and lookups go through the
API (`erp_api.client.RemoteCustomerStore`); the Sales folders stay beside the database on this PC.
A PostgreSQL database has no local database folder, so Open Customer Folder and Save As Copy
are unavailable there in Tk. Use Qt for server workspaces.

The startup picker labels SQLite files as local or example workspaces. When API mode is enabled,
the local API reports its stable workspace ID and runs module schema preparation before the
desktop shell opens. File validation/selection and existing employee-number sign-in remain local.
Use **Copy as New Workspace...** to make an independent SQLite copy with a fresh workspace ID.
If a selected file shares an ID with another saved workspace, choose whether to re-identify it
as an independent copy, keep the identity for a move or restore, or cancel.

**Server Workspaces...** opens the private HTTPS setup pilot. Enter the server URL and sign in
with your Open ERP username and password. Successful connections save only the URL and
workspace ID, not your password or session. If the ID changes, verify the workspace with the
administrator before forgetting its saved profile. Administrators can use the first-run panel
to set the company profile, check shared documents, test backups, and onboard accounts.
An account given a role on the host (Shop Floor, Office, or Admin, as in local sign-in) can open
the role-authorized **Master Schedule**. Shop Floor sees Calendar and Board, without prices,
invoice details, or comments; Office and Admin also see the Schedule and can edit schedule
status and comments or close/reopen lines. Board progress and routing actions are checked by the
API. Quotes, Blankets, payments, and other business modules remain unavailable in this Tk
window; the Qt desktop opens every screen the server serves for the role (see
[what the server workspace opens](../erp-api/README.md#what-the-server-workspace-opens)).
Setup administrator status alone does not grant a business role. See
[server setup](../erp-api/README.md#start-a-private-https-setup-pilot).
Server sessions lock after the configured idle timeout. **Lock / Switch User** signs out
immediately; expired, revoked or changed-role sessions close the open Master Schedule.
Administrators can view active sessions and revoke other users' sessions from **Manage Accounts...**.
**Audit History...** in the same panel shows the latest 100 account changes and session
revocations, with the verified actor and server UTC timestamp; host actions are labeled separately.
The history also records server Master Schedule edits, Shop Board changes, company-profile
and backup-policy changes, and server-requested snapshots without storing profile or comment
contents. Database changes are saved with their audit entries. If the server cannot save
the snapshot's audit entry, it does not keep or mirror the new snapshot.

## Optional assistant integration (training databases only)

Open **Master Schedule** once, then choose **Database > Agent API...** to review the
selected database and enable one paired assistant on this computer. The Agent API is off
until you enable it; Open ERP does not verify that the selected database is a training copy.
Use only a trusted assistant and a disposable training database, not live shop data.

**Database > Start Assistant** launches a separately installed assistant program (`.exe`,
`.cmd` or `.bat`), chosen the first time and remembered on this PC. Change it under
**Database > Assistant Program...**. A compatible assistant reads `OPEN_ERP_AGENT_ENDPOINT`
and `OPEN_ERP_AGENT_PAIRING_CODE` from its environment; they are not command-line arguments.
The assistant itself and any model subscription are not included in the ERP installer.

Depending on module permissions, the assistant can query saved production data, contacts,
record timestamps and Crystal Ball; open modules or saved records; select saved quote or
invoice PDFs in Explorer; and list a saved part, PO, job or customer's document folder and open
a listed document in its default program. It can propose an existing Part Builder step for human review:
dialog Save stages the edit, and Part Builder Save persists it. Adding PO lines to a weekly
Material Planner plan **does save directly** after approval in the assistant's chat.
API UI actions wait while a modal editor or an open drop-down list is active and retain their
normal request timeout.

The pairing code lasts 10 minutes and can be used once; paired access expires after 30 idle
minutes. Stop it in **Agent API...** or close Open ERP. Closing only the pairing window does
not stop the API. This is not an OS security boundary, and the assistant may send returned
data to its selected model. See the [Agent API details](../master-schedule/README.md#agent-api)
for supported operations and limitations.

## Update notifications

In Qt, the workspace chooser can check for Windows updates before sign-in. Its **Check
for Updates...** button works even when the server is down; without a confirmed server
version, only releases matching the current desktop contract are offered. Windows Setup
does not update a Git checkout or Linux server. Measurement modules are checked separately
after sign-in.

From 0.6.0, Windows finds the highest stable Windows version with a matching Setup in the release
list, not GitHub's **Latest** badge. That stays on 0.5.3 for the Linux updater. On 0.5.3,
check from the chooser or a private-server workspace; the local workspace's old Help check
still reads **Latest**. [Download Open ERP 0.6.1](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.6.1)
if needed. No Linux update is required.

On normal startup, Open ERP checks the public
[downloads repository](https://github.com/tjd10684-bit/Open-ERP-Downloads) in a background
thread, at most once every 24 hours per Windows user. No GitHub account/token is needed.
The request sends no shop records, database paths or documents. It contacts GitHub's public
release API with an application/version User-Agent.

For a newer stable release, **Update now** asks before downloading Setup. Open ERP verifies
the installer size and SHA-256, checks for unsaved work and starts the wizard. Releases
without a usable checksum link offer the download page instead. Drafts and prereleases are
not offered. Qt retries interrupted transfers, logs each stage and checks the running version
on the next installed launch. **Troubleshoot...** on the Qt chooser or Help menu can check
release details and the cached installer without launching Setup.

The top toolbar's **Help > Check for Updates...** checks immediately, bypassing the daily
limit, and reports up-to-date/no-release/network-error results. Automatic network failures
are logged without interrupting work, and count as that day's attempt. The timestamp is kept
in local `update-check.json` next to the user's other settings, not in the shop database.
New-release prompts wait while another modal dialog or an open drop-down list is active; checks
stop polling when the app closes or times out. Self-tests do not schedule network checks.

The first public release containing this feature is **0.1.9**. Older installed builds
need that installer once before they can notify users about later releases.

Signed in to a private server, versions newer than 0.4.8 offer only releases that server
accepts, and a sign-in the server refuses offers the matching release, even an older one
([Updates](../../packaging/README.md#updates)). `updates.release_for_server` picks it from
each release's `OpenERP-contract-<n>.txt` label.

## Smaller screens and display scaling

Every module in the main Open ERP window has a scrollable content area. When the window
or monitor scaling leaves too little room, use the right-hand scrollbar or the mouse wheel
over the form to reach the bottom controls. Screens scroll vertically only: each screen
fits the window width, and wide tables (such as the Master Schedule) keep their own
horizontal scrollbars, so there is never a second, competing sideways bar.

Tables, lists, and existing scrollable tabs retain their own scrolling. Moving keyboard
focus to an offscreen form control scrolls it into view with the minimum necessary movement.
Focus changes on layout containers or already-visible portions of tables do not move the module
scrollbar; tables continue to use their own scrollbars. The sidebar and menu ribbon stay
in place, and switching modules preserves each screen's scroll position.

**Back / Forward navigation:** the menu ribbon's **◀ Back** and **Forward ▶** buttons (or
**Alt+←** / **Alt+→**) walk a browser-style history of visited modules, including jumps made
by cross-module actions such as Master Schedule's "Open in Part Builder...". Because module
screens stay alive when hidden, going back returns to the screen exactly as it was left -
the same record, scroll position and any unsaved edits - rather than a snapshot. Visiting a
new module clears the Forward stack, history is capped at 50 entries, and the buttons are
disabled (and shortcuts ignored) while a modal dialog or drop-down list is open.

## To Do summary

[todo_summary.py](./src/master_front_end/todo_summary.py) (data, settings, PDF) and
[todo_window.py](./src/master_front_end/todo_window.py) (window and the administrator dialog). The
shell opens the window 1 second after startup (`MasterShell.show_todo(automatic=True)`), unless "Don't
show again today" was ticked on this PC, and from the **To Do** button at the right end of the ribbon
(shown to anyone who can open Master Schedule). It is a plain, non-modal `Toplevel`, so it can be
moved or left behind the main window; `show_todo` brings an already-open one forward and refreshes it.

- **Sections.** Purchase Orders: lines that are not closed, finished or blanket balances, due within
  the PO window (default 14 days). Invoices: unpaid invoices (one row per invoice) whose payment due
  date is within 5 days. Quotes: open quote follow-ups whose reminder is within 5 days. Everything
  already overdue is included, first in each section, red; within 3 days is amber. No dollar amounts.
  The data comes from `ScheduleStore.load_rows()` (the same rows the Master Schedule colors) and
  `FollowUpStore.list_sent()`.
- **Who sees what.** A signed-in non-administrator sees only their own quotes (the Quotes tab rule);
  `access.schedule_limited` (Shop Floor view) gets only the PO section.
- **Opening records.** **Open...** or double-click calls `module_registry.open_todo_record(kind, id)`
  (`po`, `invoice` or `quote`), which checks the module permission, then raises the main window.
- **Shared settings.** The three day counts and the all-clear messages live in `suite_metadata`
  (`todo_po_days`, `todo_invoice_days`, `todo_quote_days`, `todo_messages`), edited by administrators
  under **Database > To Do Settings...**; no table was added. A saved empty message list turns the
  messages off.
- **Per-PC.** "Don't show again today" is the date in `%APPDATA%\Open ERP\todo-summary.json`; it only
  silences the startup pop-up.
- **Print...** writes a one-page PDF to the temp folder and opens it in the default viewer.
- Tests: [test_todo_summary.py](./tests/test_todo_summary.py).

## Running it

Install the local modules editable in the same environment, before the shell. Finance
declares its local source dependencies, and the shell declares Finance/Expense Tracker;
installing them in dependency order prevents pip from looking for these private packages
on PyPI:

```powershell
pip install -e .\libs\qms_common
pip install -e .\packages\customer-registry
pip install -e .\packages\metrology-library
pip install -e .\packages\material-certificates
pip install -e .\packages\material-planner
pip install -e .\packages\part-builder
pip install -e .\packages\inspection-front-end
pip install -e .\packages\quote-builder
pip install -e .\packages\po-builder
pip install -e .\packages\job-traveler
pip install -e .\packages\invoicing
pip install -e .\packages\crystal-ball
pip install -e .\packages\master-schedule
pip install -e .\packages\expense-tracker
pip install -e .\packages\ledger
pip install -e .\packages\finance
pip install -e .\packages\master-front-end
open-erp
```

The suite prompts for one shared SQLite database at startup. Part Builder, Quote Builder, and
Metrology use that selected file.

**Example database.** The first time Open ERP starts on a computer with no databases listed, it
creates `Documents\Open ERP Example\Example.sqlite3` and selects it in the database window. It is
filled with a made-up shop ("Example Precision Machining"), linked business records, and an
owner-approved snapshot of the live collet/drill/reamer reference catalog, but no documents.
Testers can change it freely. **Example Workspace...**, under the arrow beside **Open Existing...**
in the startup workspace chooser, opens it again later, or replaces it with a fresh copy. Computers that already list a database are left
alone. `example_data.build_example_database` builds it, and
`python -m master_front_end.example_data <path>` makes one by hand.

### Example coverage

Existing example copies are not silently upgraded or overwritten. Choose **Example Workspace...**
(beside **Open Existing...**) at startup and request a fresh copy to get updated seed records (this discards edits to the
example database only). The live database and its files are not read when building examples.

New examples carry an explicit example-timeline marker and date anchor. Whenever the main
Open ERP app opens one, it moves the fictional business dates by the days since the previous
opening, once per date. PO, component-job and traveler due dates move together, as do invoice
and payment dates, expenses/credits, bank periods/activity, quote follow-ups, shifts, calibration
dates and stock checks. Forecast years and budget months stay current. Record IDs, quantities,
prices, practice edits, Board progress and current bank matches/reviews are preserved; an
already-stale route or changed match is not cleared. A failed refresh rolls back as a unit.

All unfinished seeded production is due today or later, including nested components, and
the blanket is due 64 days after the timeline anchor rather than on a fixed December date.
The deliberately late invoice, quote follow-up and calibration examples retain their relative
ages to demonstrate those warnings. Dates refresh on **opening**, not at midnight while the
app stays open; manually entering a past due date can still demonstrate overdue production.
Audit timestamps, imported-file identities, external documents/drafts and the historical
reference-tooling catalog are not rewritten. Older unmarked examples need one explicit reset.
A filename such as `Example.sqlite3` alone never enables date changes in a real database.

| Module | What to explore |
|---|---|
| Part Builder | Nine builds: EX-100 A (obsolete) / B (active), EX-200 A, EX-300 C, EX-400 A, EX-510 spacer-carrier subassembly, and EX-500/501/502 mounting assemblies using Component quantities / Assembly quantity / Commodity pricing. The same spacer is made separately for the carrier and its parent. Bar and plate yield, purchased hardware, flat costs, linked expenses, charge/note steps, repeat Turn/Mill/Turn routing, work-center override and part-linked tooling wear. |
| Quote Builder | Nine quotes with 25/50/100 tiers, frozen costs, employee salesperson/work contacts and lead times. EX-Q-003 demonstrates anodize minimum job/per-piece costs and a manual price override; unsent EX-Q-004 includes a No Quote line with a reason. EX-Q-007/008/009 freeze the three assembly pricing policies. Follow-ups: EX-Q-001 Won, EX-Q-002 Open with a late reminder, EX-Q-003 Open due in two days, EX-Q-005 Lost, and EX-Q-006 No response. No notes files (the example has no document folder). |
| PO Builder | Five Standard orders, a 300-piece Blanket and two numbered Releases (60 + 40). EX-PO-005 has three assembly lines. Saved prices coexist with EX-PO-004's deliberately unknown price at quantity 37. |
| Job Builder | Eighteen linked jobs/travelers, including nine internal component jobs. Nested components have scaled quantities and dates five days before their parent, plus one explicit date override. Purchased hardware shows Received and awaiting receipt. EX-PO-004 intentionally has no traveler; charge-only pricing and Sub Component steps are not printed as production operations. |
| Invoice Builder | Paid/closed, fully invoiced/unpaid and partially shipped/billed examples, with check payment and outstanding balances. |
| Master Schedule / Board | New/provisional, Material, Saw, Lathe, Inspection, Complete and Delivered cards; reviewed routes, completion/history and repeat visits. Expand EX-PO-005 in By PO for the assembly hierarchy, internal billing and 2-of-5, 4-of-5 and 5-of-5 readiness. Components have independent progress without adding billable revenue. One paid/delivered line is closed; use Show closed to see it. Delivered cards require Show delivered on the board. The Quotes tab lists five sent quotes (one late, one due soon, and Won, Lost and No response examples). |
| Machine Capacity | Saw, two lathes, VMC and inspection bench, varied weekday/hour availability plus a disabled spare VMC. Complete source-route estimates contribute to load even before the first move; Material/Outsource capacity remains explicitly unconfigured. |
| Crystal Ball | Nine customer/part/revision identities with three previous years of quantity/revenue, checked stock and current orders for projections, rankings and forecasting. |
| Material Planner | Five open bar-stock lines tied to orders/releases, certificate metadata and a 144-inch purchase-length override. Blanket parent is not double-counted and the plate order is not misrepresented as bar stock. |
| Contact Registry / Sales | Three customers with purchasing and engineering contacts, three suppliers and NET30/45/60 terms. Sales can select those customers; folders and contact documents are created only on user action, not by the seed. |
| Employee Registry / Time Tracker | Three active employees and one former employee; hourly/annual pay, personal/work contacts and emergency details. Split daily shifts and an overnight inspection session across the previous month boundary. |
| Expense Tracker | Nine fictional purchases and one supplier credit across multiple categories, quantity/flat-price lines, tax and shipping. EX-BILL-008 is owner-paid; EX-CREDIT-001 applies $30 of a $50 credit to EX-BILL-009, leaving $20 available. No receipts are attached. |
| Finance | Actuals/receivables, partial billing, unpriced work, monthly/annual/hourly budgets and a one-off adjustment. The 200-piece blanket remainder has NET45 terms. "Example Checking" has a reviewed earlier statement and a current one with matched (including grouped and outside-period sources), partial, changed source, unresolved, classification and suggested-match examples, plus excluded pending activity. One older deposit lies outside both statements. "Example CSV-only Checking" demonstrates native PNC activity in an interim period with unknown balances, not false zero balances. No bank files are attached. |
| Tooling Library | Eight fictional items, a holder/collet/cutter assembly and a saved wear profile linked to EX-200, plus **159 collets, 422 drills and 628 reamers** copied with **1,241 supplier-price rows** from the owner-approved October 26, 2026 catalog snapshot. Dimensions, series, links, pack quantities, prices and price dates are retained; record IDs are new. |
| Metrology Library | Four fictional instruments with current `EX-TYPE-NUMBER` asset tags, shared-list categories, ranges and calibration dates, including one overdue instrument. |
| Material Library / Inspection | One metadata-only material certificate. No certificate PDF, drawings, inspection plans or results are generated by normal Example Database setup. These file-backed demonstrations remain deferred. |

The reference tooling snapshot is bundled in `assets/example-tooling-catalog.json` and works
offline; it is **not** a live synchronization or current-price guarantee. Only the approved
catalog categories and supplier-price rows were copied, not customer orders, employee data,
tool assemblies or other live shop records. The guided-tour builder uses these same assembly
records rather than adding a second tour-only assembly. The existing `build_example_inspection` helper is
still available for isolated tour/document generation, but normal example setup does not call it.
Backup/restore covers the records, not any external files a tester later adds.

Hourly, close-time, and on-demand recovery snapshots include a
SQLite backup and readable per-module JSON exports; see the root README for recovery and Google
Drive safety guidance. Each snapshot also writes a `manifest.json` listing its module exports;
restoring from exports refuses a snapshot missing any listed file. Older snapshots without a
manifest still restore, with a warning naming any known module exports they lack.

**Database > Document Folder...** sets up the database's document folder (ADR 0020). Choose a
folder on the shared drive; Open ERP marks it with a hidden `.open-erp-root` file and creates
the standard `100`-`900` folders without changing existing files. Each computer then finds it
automatically, whatever drive letter the shared drive uses; **Locate...** points a computer at it
by hand. **Open Document Folder** opens it in Explorer.
**Document Inbox...** lists `900 INBOX`: drop files there, pick a contact, part, PO or job,
and **File Selected** copies them into that record's folder. [Qt](../master-qt/README.md)
uses the workspace API. If you confirm removal, it checks that both copies still match
before moving each successfully filed original to the 90-day recycle area.
**Folder Cleanup...** reviews retained part revision folders in a searchable, sortable list.
Only folders recorded when a part was deleted through Open ERP **after this feature was
installed** can be permanently removed. Select individual folders or **Delete All Eligible...**;
the confirmation lists every target and requires typing `DELETE`. Nothing is deleted by a scan
or reminder. Files are **not** sent to the Recycle Bin, and database recovery snapshots do not
contain document files: back up the Document Folder separately first and stop other users
editing the selected folders during cleanup.

Older tagged folders with missing part IDs and untagged folders in the standard
`100 CUSTOMERS/<contact>/PARTS/<part>/REV <revision>` (or `NO REV`) layout are review-only
orphan candidates, never eligible for deletion here. Select them and **Rename Orphans...**
to add the searchable `ORPHANED - ` prefix after confirmation. Contents remain untouched.
Untagged folders may be legitimate manual archives, and renaming can break external links;
open and inspect them before accepting. Active/obsolete records, part/revision history and
document/folder links protect folders; cleanup rechecks under a database write lock and
refuses root/parent folders, external paths, junctions, symbolic links and nested tagged
records. New inspection workbooks also block deletion. Empty parent folders are retained.
An inaccessible root or scan error is reported, not treated as an empty list; partial
filesystem deletion failures are reported per folder.

A non-blocking **monthly folder cleanup** notice appears while Open ERP is running, initially
on first use with a configured Document Folder, and again each calendar month. **Review
Folders...** or **Dismiss This Month** acknowledges the reminder for the connected database
and document root, shared across computers. Checks also run hourly during long sessions.
There is no background service or automatic filesystem deletion when the app is closed.
Cleanup provenance and reminder state are included in document JSON recovery exports.

**Company Profile...** sets the name, address, phone, email and logo printed at the top of
quotes, invoices, job travelers and inspection reports. It is saved in the database, so every
computer prints the same letterhead.
Right-click the **Logo** area and choose **Help: Company Logo** for embedded storage, shared report
effects, fixed proportional sizing, white/transparent margins, PNG vs JPEG, resolution and
printer color limits. Packing labels trim blank logo margins; other reports retain them.
Changing the profile affects regenerated documents, not PDFs/images already saved.
The logo area previews the saved or newly chosen image, proportionally fitted on white
without changing the stored artwork. Choose/Clear updates it immediately; Save commits
the change and Cancel leaves the database unchanged.

**Application icon** is separate from the report logo. **Use company logo...** starts
from the current logo (including an unsaved replacement), or **Choose image...** accepts
a PNG/JPEG under 5 MB and up to 25 million pixels. Drag the square and adjust **Crop size**
while viewing 16/32/64-pixel previews, then choose **Use crop**. A cropped area of at least
256 x 256 pixels is recommended; smaller images are accepted with a quality notice.
Open ERP stores a 256 x 256 PNG, retaining transparency and discarding image metadata.
Neither the source file nor the report logo is modified. Cancelling either dialog
discards its pending change; **Use default** removes the custom icon on Save.

The icon is stored with the company profile and included in recovery snapshots. Save
updates the running app and existing/future dialogs; later launches use it after the
company database opens. The database chooser, installed executable, installer and
desktop/Start-menu shortcuts keep the standard Open ERP branding. Other already-running
computers pick up the saved icon when they reopen the app. A corrupt saved icon is logged
and falls back to the default without breaking reports. Profile fields scroll on short
windows while Save/Cancel remain visible.

**Company Color > Choose...** sets one shared color for report accent bars and colored
table headers (default `#D71920`). Header lettering automatically uses black or white for
contrast. A full-width sample header bar directly below the logo previews the selected
color and contrasting lettering immediately, before Save. This is a branding sample,
not a print-mode preview; the logo stays unchanged and physical printing may differ.
Quote, traveler, invoice/packing-slip/signature and inspection reports use it;
inspection Pass/Fail/Skip/Incomplete/Pending status colors remain fixed.
**Packing labels > Color / Monochrome** is also saved in Company Profile, shared by all
computers using that database. Color labels use Company Color for the customer heading,
black details and the original logo colors. Monochrome labels use black text/grid and a
grayscale logo, in both PDF and PNG output. These settings affect regenerated documents,
not files already saved, and do not alter the original logo or app theme.

## User guide

**Help > User Guide...** opens the bundled plain-text
[user-guide.txt](../../libs/qms_common/src/qms_common/assets/user-guide.txt), organized by sidebar
group and module, including the complete Inspection workflow. Both this shell and standalone
Inspection use the same guide and searchable viewer from `qms_common.user_guide`; there is no
separate inspection guide to maintain. The viewer is read-only:
select text and press Ctrl+C or use Copy All. No edits are written back to the guide.
Context help opens this same guide at the relevant topic instead of duplicating its text.
The guide ships with `qms-common` and is collected by both installers.

Search for **Keyboard shortcuts** for the quick reference: Ctrl+S saves the focused editor;
Quality Builder uses Ctrl+R for the current measurement, Ctrl+M for optional capture and
Ctrl+N for the next completed part. The guide explains pedal setup, focus and press/release safety.

**Help > Guided Tour** opens the bundled, offline
[picture tour](src/master_front_end/assets/guided-tour.html), including a shortcut reference and
tester checklist. The Qt refresh is staged: 21 pages across Getting Started, Job Pipeline,
Quality Builder, Invoice Builder, Master Schedule (By Job, By PO and Blankets) and Shop Board
have current screenshots. The other pages and checklist are labeled Legacy Tk.
To refresh the current Qt section, edit [tour/qt_core.toml](tour/qt_core.toml) and run from the
repository root:

```powershell
$sourceRoots = foreach ($root in @('packages', 'libs')) {
    Get-ChildItem $root -Directory | ForEach-Object {
        $source = Join-Path $_.FullName 'src'
        if (Test-Path $source) { $source }
    }
}
$env:PYTHONPATH = $sourceRoots -join ';'
.\.venv\Scripts\python.exe packages\master-front-end\tour\build_qt_core_tour.py
.\.venv\Scripts\python.exe -m pytest packages\master-front-end\tests\test_user_guide.py -q
```

The Qt generator uses a temporary example workspace, documents and settings, with an empty
measurement-module location. It forces Qt's offscreen platform, uses Segoe UI 9 pt when installed
(otherwise offscreen Qt takes the PC's first font alphabetically) and captures only its own
window; `--inventory` lists the controls on the refreshed pages. Screenshots show the temporary
folder path, so set `$env:TEMP` and `$env:TMP` to a neutral folder such as `C:\Temp` first to
keep your Windows user name out of them. The old `build_tour.py` is a
legacy Tk desktop-capture tool and requires an explicit `--legacy` flag. Commit the generated
HTML alongside its source. Screenshots do not verify physical gauge hardware.

Or from VS Code: **Run and Debug** panel -> **Run: Master Front End** (`F5`). See the root
[README](../../README.md#runningdebugging-from-vs-code-no-packaging-required) for details.

## Version, Help menu and error log

`master_front_end.__version__` is the suite's version. It appears in the window title and in
**Help > About Open ERP...**, which also shows the database in use and the error log location.
`diagnostics.py` writes a rotating log to `%APPDATA%\Open ERP\logs\open-erp.log`; it draws no
window, so Qt uses it too. Tk's `__main__.install_error_handler` shows an "Open ERP Error"
dialog for unexpected errors instead of failing silently.
**Help > Open Error Log Folder** opens that folder.

`open-erp --self-test` (or `OpenERP.exe --self-test`) opens every module and checks the PDF,
barcode, Excel and drag-and-drop libraries against a temporary database, logs the result and
exits with 0 or 1. It exists to check installed builds; see [packaging](../../packaging/README.md).

## Session timeout and drafts

The shop shares one SQLite file, so `session_timeout.py` closes an idle window. After
**Database > Session Timeout...** minutes (default 60, 5-480, stored in the database so it
applies on every PC) without keyboard or mouse use, a topmost warning counts down the last two
minutes with an **I'm still here** button. At the limit, every screen implementing
`qms_common.session.SessionParticipant` is saved unattended: questions get the cautious answer
and dialogs are cancelled. Anything that still can't be saved is written as a draft file in
`<database name>_drafts` beside the database. A recovery snapshot is taken, then a lock message lists
what happened and closes Open ERP when acknowledged. Drafts are offered at the next start and
under **Database > Unsaved Drafts...**, which reopens one in its module for the user to finish
and Save. Any new screen with a Save button should implement the participant protocol.

## Synced-copy check

A database on Google Drive can be overwritten when one PC opens a copy Drive has not finished
updating and saves it over newer work. `qms_common.sync_guard` records a *save stamp* (counter,
UTC time, PC name and user) in `suite_metadata` and in `<database name>.open-erp-stamp.json`
beside the database whenever the session changed the file. The stamp is written at close,
hourly and at a session timeout, always just before the recovery snapshot (whose
`manifest.json` also carries it), and even when backups are off. A session that changed
nothing writes nothing.

`main()` runs `sync_guard_dialog.confirm_safe_to_open` after the picker and before any schema
upgrade writes to the file:

- If the sidecar or one of the ten newest snapshot manifests has a higher counter than the
  database, a **Database Copy Is Out of Date** window names the PC and time of the newer save and
  offers **Retry** (check again once Drive has caught up), **Exit**, or **Open Anyway**, which is
  enabled only after typing `OPEN`. Opening anyway stamps this copy as the newest, so a backup
  restored on purpose is not blocked again.
- `<database name>.open-erp-in-use.json` marks the database as open on a PC. If another PC's
  marker is present, a warning says where and since when (or that Open ERP closed unexpectedly
  there) and asks whether to open anyway. The marker is removed when this PC closes Open ERP.

The example database and `--self-test` skip both checks. The check only works once Drive has
delivered the small sidecar files, and only PCs running 0.2.23 or later write stamps.

## Sign-in and permissions

[access.py](../erp-api/src/erp_api/access.py) adds an opt-in, per-database Employee # sign-in.
The shared picker shows an **Employee #** box when given an `authorize(path, number)` callback;
`main()` passes `access.sign_in`, which reads the chosen file without changing its schema,
skips the example database, and raises `AccessDenied` (the picker stays open with the message)
for a blank, unknown, inactive or role-less number. A database whose access tables are missing,
whose sign-in is off, or where no active numbered employee still has `access_admin` opens with
full access. `MasterShell(root, access=...)` lists only permitted modules, opens the first one,
shows the employee in the title, and `open_module` returns False with a message for any other
module; `module_registry` jump helpers stop there, and Master Schedule receives only the
callbacks for permitted modules plus `limited=True` (Calendar and Board tabs only) unless the
`master_schedule_full` permission is granted. Time Tracker opens as
`TimeTrackerFrame(parent, employee_id=access.own_time_only)`: locked to the signed-in employee
(employee box disabled, other people's drafts refused) unless one of their roles has
`all_employees` (Everyone's time).

Tables (`access_settings`, `access_roles`, `access_role_permissions`, `access_employee_roles`,
`access_employee_overrides`; schema version `access` 2) live in each database and are in the
recovery export as `access.json` (optional for older snapshots). An employee can hold several
roles and gets everything any of them allows. The 11 role templates (`access.ROLE_TEMPLATES`:
Admin, Office, Shop Floor, Estimating & Sales, Production Supervisor, Quality, Accounting,
Engineering / Programming, Shipping & Receiving, Human Resources, Auditor) are seeded once, and
server accounts share the same roles ([ADR 0030](../../docs/adr/0030-standard-editable-roles.md)).
Upgrading from version 1 keeps each person's role and adds Make changes to every role, Prices to
roles with the full Master Schedule and Everyone's time to roles with `access_admin`, then adds
any template whose name is still free. The frozen Tk dialog gives one role per employee and
replaces the roles of anyone it changes. **Database > Users & Permissions...** ([access_dialog.py](./src/master_front_end/access_dialog.py))
edits them; saving with sign-in on requires at least one active numbered employee with
`access_admin`. Changes apply at the next sign-in. A new module is not added to existing roles
automatically. This is a convenience guard, not security.

Administrators also see **Database > Margin Colors...**, which opens Quote Builder's
`MarginLimitsDialog` ([margin_settings.py](../quote-builder/src/quote_builder/margin_settings.py)).
It sets the shop-wide **Red below** and **Green above** limits (defaults 25% and 50%) used by
Quote Builder's Margin column and Crystal Ball's Pricing tab; the colors are fixed.

## How a module gets into the sidebar

Every module listed in [module_registry.py](./src/master_front_end/module_registry.py) is a
`ModuleEntry(module_id, label, group, build)`. `build(parent)` populates a per-module container
`Frame` in place (packing whatever that module needs inside it) and optionally returns a
menu-builder function, called whenever that module becomes active, to add module-specific menu
items to the shared top ribbon. `group` must be one of the section names in `GROUPS` and controls
which sidebar section the module's row appears under.

A module's content is only built the **first time** its sidebar entry is selected, not at shell
startup. The shared database is selected before the shell starts, so modules do not independently
connect to conflicting databases.

- `_build_placeholder()` is only used as Metrology Library's fallback when it can't start;
  every module in the sidebar is now real.
- **Real modules** (Part Builder, Quote Builder, PO Builder, Job Traveler, Quality Builder,
  Invoicing, Contact Registry, Metrology Library, Master Schedule, Crystal Ball and Expense
  Tracker, Finance, Material Library, Material Planner and Tooling Library) import that module's own `app`/`gui` module
  directly and embed its existing screens - see `_build_inspection_front_end()` and
  `_build_metrology()` in `module_registry.py`.

Finance embeds P&L Overview, Breakdowns and Projections. Revenue timing can use invoice,
PO received, delivery-due or payment dates. Its source drill-down opens saved POs,
invoices/purchases in their owner screens without discarding unsaved edits. Finance and
Expense Tracker also protect unsaved edits on shell close. See the
[Finance README](../finance/README.md) for actual-versus-planning scope and budget defaults.
Quality Builder's normal-close guard also waits for queued confirmed-measurement writes.
If a write fails, Retry attempts it again; Cancel leaves the window open with the unsaved
results. This guard runs before hiding the window and taking the close-time snapshot, and
is shared with standalone Inspection.

## Adding a real module here once it's built

1. In the module's own package, expose a `build_content(parent) -> Widget` function (and, if it
   has its own menu items, an `add_*_menu(menu_bar, ...)` function) - following the pattern
   already used by [inspection_front_end.app](../inspection-front-end/src/inspection_front_end/app.py).
2. In `module_registry.py`, replace that module's `_build_placeholder(...)` partial with a small
   `_build_<module>(parent)` function that imports and calls the module's real `build_content`,
   the same way `_build_inspection_front_end` does.
3. Install the module editable into the shared `.venv`
   (`pip install -e .\packages\<module-name>`). If declaring local dependencies, install them
   editable first and update the root install order; these packages are not published on PyPI.

The shell normally talks only to `ModuleEntry.build` and `ModuleEntry.group`; modules with
unsaved-edit guards also need to be included in the shell's close check.

## Layout

- `pyproject.toml` — package metadata, dependencies (every module it can embed), console-script entry point (`open-erp`).
- `src/master_front_end/shell.py` — the sidebar + content-area layout and module-switching logic.
- `src/master_front_end/module_registry.py` — the list of modules shown in the sidebar and how each one builds its content.
- `src/master_front_end/__main__.py` — the entry point.
- `src/master_front_end/todo_summary.py`, `todo_window.py` — the To Do summary (see above).
- `src/master_front_end/updates.py`, `module_updates.py` — Open ERP release and measurement-module
  update checks and verified downloads, shared with Qt; `update_dialogs.py` and
  `module_update_dialogs.py` add Tk's windows and prompts.
- `tests/` — pytest test suite (constructs a real Tk window, so needs a display).
