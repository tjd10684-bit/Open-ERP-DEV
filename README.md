# Open ERP

**[Open ERP 0.6.2](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.6.2)**
for Windows works with **[Linux server 0.5.3 or 0.6.1](./docs/linux-server-install.md)** (API
contract 2). Leave an existing 0.5.3 server running. New servers install 0.6.1 with the
[setup screens](./packages/server-setup/README.md). The release also has the first
[Android app](./clients/mobile/README.md) for testers.

Umbrella workspace for TD Manufacturing's in-house QMS/ERP applications. Each module is an independently
installable Python package under [packages/](./packages), so modules can be developed, tested, and
packaged on their own while sharing common tooling and the selected Open ERP SQLite database.

The code lives in a local git repository. The shared SQLite database stays on Google Drive and is
selected at startup. See [Working across two locations](#working-across-two-locations-git) below.

## License

Copyright (C) 2026 TD Manufacturing.

Open ERP is free software: you can redistribute it and modify it under the terms of the GNU Affero
General Public License as published by the Free Software Foundation, either version 3 of the License
or (at your option) any later version. It is distributed in the hope that it will be useful, but
**without any warranty**; without even the implied warranty of merchantability or fitness for a
particular purpose. See [LICENSE](./LICENSE) for the full text.

- **Source code.** The complete corresponding source of every released version is attached to that
  release at <https://github.com/tjd10684-bit/Open-ERP-Downloads/releases>, as a source zip beside the
  installer. If you modify Open ERP and let other people use it over a network, the AGPL requires you
  to offer them your modified source.
- **Third-party software.** The installer bundles other open-source components (Python, Tcl/Tk,
  PyMuPDF, ReportLab, Pillow, openpyxl and others) under their own licences. Their notices are in
  `THIRD-PARTY-NOTICES.txt` in the install folder. PyMuPDF is AGPL-3.0, which is why Open ERP uses the
  same licence.
- **Measurement modules** (gauge connections such as the U-WAVE module) are separate programs that
  talk to Open ERP over JSON-RPC. The Open ERP Module SDK that they are written against is MIT
  licensed, so a module may use any licence. The U-WAVE module is AGPL-3.0-or-later.

## Layout

The [Qt desktop client](./packages/master-qt/README.md) is the Windows release client.
Its folding sidebar opens API-backed editors, the shop board, inspection, planning, finance
and registry screens. **Saves change the connected workspace.** Back up the database and
document folder before updating, and update all PCs sharing workbooks together. Tk is frozen
for new features and remains available for rollback until the cutover is complete
([ADR 0027](./docs/adr/0027-qt-only-desktop-client.md)).

**Open ERP 0.6.2** (Windows only) adds **Reset Workspace** to the server chooser. It appears
after a server reports a different workspace and clears only that saved workspace, keeping the
server's certificate. **Forget Server** removes a saved server completely.

**Open ERP 0.6.1** adds the [Android app](./clients/mobile/README.md) (shop board, material
at the saw, contacts and notes) and a QR code on **Server Access > Connection Code** for the
phone to scan. New Linux servers can be installed over SSH with the
[setup screens](./packages/server-setup/README.md). API contract 2 is unchanged and existing
0.5.3 servers need no update.

**Windows 0.6.0** puts private-server accounts and roles under **Administration > Users &
Permissions** for owners. **Server Access**, **Server Health** and **Updates & Troubleshooting**
open in the workspace. On a 0.5.3 PC use **Check for Updates...** on the workspace chooser.
GitHub's **Latest** badge stays on 0.5.3 for the installed Linux updater; use the Windows
link above if an older desktop does not find the installer.

**Open ERP 0.5.3** groups administration into **Company Settings** (with a live quote
preview), **Document Management**, local **Users & Permissions** and **Database & Backups**.
**Folder Cleanup > Rebuild Part...** links an eligible orphan folder and its drawings to
a blank part revision. The desktop can check for Windows updates before sign-in. API
contract 2 is unchanged. [Upgrading older Linux installations to 0.5.3](./docs/linux-server-install.md#manual-server-update)
is manual; the optional [Server Updates](./docs/linux-server-install.md#optional-server-updates)
helper lets a setup administrator approve future compatible releases from Server Health.

**Open ERP 0.5.2** fixes Server Health on servers whose Prometheus refused 0.5.1's network
errors query.

**Open ERP 0.5.1** adds CPU temperature, network traffic and errors, and server uptime to
Server Health, with Alerts and Connected devices as drawers. API contract 2 is unchanged.

**Open ERP 0.5.0** adds standard, editable roles (a person may hold several;
[ADR 0030](./docs/adr/0030-standard-editable-roles.md)) and **IT & Systems > Server Health...**
for server setup administrators ([ADR 0031](./docs/adr/0031-replaceable-monitoring-provider.md)).
It uses API contract 2: update the server and every desktop together.

**Open ERP 0.4.10** added two sidebar groups without removing the Database
or Help menus. **Administration** follows the business Admin role. **IT & Systems** lets
server setup administrators manage accounts and backups without a business role. Local
administrators see both groups.

```
Open_ERP/
├── packages/               # one folder per application module
│   ├── master-front-end/       # single-window shell: sidebar of all modules, launch this one
│   ├── master-qt/              # in-development Qt desktop client
│   ├── inspection-front-end/   # part inspection desktop app
│   ├── metrology-library/       # inspection-tool inventory + calibration tracking
│   ├── part-builder/           # how a part is built + its cost (operations, expenses)
│   ├── quote-builder/          # customer quote from a part build (quantity-tier pricing)
│   ├── po-builder/              # placeholder - records a customer PO, creates the Job record
│   ├── job-traveler/           # placeholder - router/work-instruction documentation
│   ├── invoicing/              # placeholder - Invoice/Packing Slip/Signature Page from a job
│   ├── master-schedule/        # PO-line schedule, calendars, operation-aware shop board and load
│   ├── crystal-ball/           # part history by year, 3yr avg, pace, stock, how many to build, rankings
│   ├── customer-registry/      # Contact Registry: customer/supplier companies and contact people
│   ├── time-tracker/           # manual work sessions, Sunday-first calendar and daily/weekly hours
│   ├── expense-tracker/        # actual purchases, categorized expenses and spending overview
│   ├── finance/                # ledger reports, AP aging, bank reconciliation and planning
│   ├── tooling-library/        # tool catalog, tool assemblies, Fusion 360 import, build sheets
│   └── _module_template/       # copy this to scaffold a new module
├── libs/
│   └── qms_common/         # shared code + suite-wide conventions (see ENTITY_KEYS.md)
├── data/                   # README only; legacy business records stay outside the repo
├── docs/
│   └── adr/                # short write-ups of significant structural/technical decisions
├── packaging/              # builds OpenERP.exe and the Setup installer for coworkers (see its README)
│   └── linux/              # shop server install kit (see docs/linux-server-install.md)
├── HANDOFF.md              # running notes for the next working session
└── .vscode/                 # shared editor settings; open Open_ERP_v001.code-workspace for all modules
```

Each package under `packages/` follows the same shape:

- `pyproject.toml` — installable package metadata, dependencies, console-script entry point.
- `src/<package_name>/` — the actual Python package (import root).
- `tests/` — that module's test suite.
- `README.md` — how to run/build that specific module.

[master-front-end](./packages/master-front-end/README.md) is the single window you actually run
day to day: a vertical sidebar grouping every module into four sections - **Job Pipeline**
(Part Builder, Quote Builder, PO Builder, Job Traveler, Quality Builder, Invoicing, in process
order), **Planning & Reports** (Master Schedule, Crystal Ball, Material Planner), **Business Operations** (Contact
Registry, Sales, Expense Tracker, Finance), and **Quality & Tooling** (Metrology Library, Tooling
Library) - opening on Part Builder by default, with each module's own screens shown as horizontal
tabs when selected
(see [Running/debugging from VS Code](#runningdebugging-from-vs-code-no-packaging-required) below).

Four of the modules it hosts are real, working applications: two carried over from the
original two-folder layout, [inspection-front-end](./packages/inspection-front-end/README.md)
and [metrology-library](./packages/metrology-library/README.md), plus
[part-builder](./packages/part-builder/README.md) and
[quote-builder](./packages/quote-builder/README.md), which together recreate the "Quote Sheet"
tab from the original Excel workbook: Part Builder describes how a part is built (Operations,
Additional Expenses), separating value-add work from other charges; Quote Builder loads a saved
part build and applies customer/quote header info, quantity-tier markup only to the value-add
cost, then adds other charges to produce a Price Each. Part builds and quotes are now stored as
related records in the selected shared SQLite database; Metrology's inventory tables are also
initialized in that database when the suite starts. PO Builder, Job Traveler, Contact Registry,
Invoicing, Master Schedule, Crystal Ball, Expense Tracker and Finance are also real modules now
(see their own READMEs). Finance shows management P&L, source breakdowns, receivables and
editable forecasts, and supports bank reconciliation, accounts payable and General Ledger.
Every module in the sidebar is now a working module.
By default, the primary desktop workflows use the [ERP API](./packages/erp-api/README.md).
All six Finance tabs switch together; reports and original bank files use the same API host,
while exports are generated on the desktop. Without API mode, standalone behavior is unchanged.
The chooser's **Private Server** tab connects to a separate [private HTTPS setup pilot](./packages/erp-api/README.md#start-a-private-https-setup-pilot)
for account sign-in, administrator setup and the business screens already checked for server
use ([what the server workspace opens](./packages/erp-api/README.md#what-the-server-workspace-opens)).
It never needs database credentials on the desktop, and a new PC adds the server with a
**connection code** from its administrator, without administrator rights or a certificate
install. To set up the shop server itself, follow the
[Linux server install guide](./docs/linux-server-install.md).
**Example Workspace...** (the arrow beside **Open Existing...** in the startup chooser) offers
linked sample records covering costing, quotes, blanket/releases, board progress, machine
capacity, employees/time and planning.
Business data is fictional; the owner-approved collet/drill/reamer catalog is a bundled
reference snapshot. No supporting documents are generated by default. See the
[example coverage map](./packages/master-front-end/README.md#example-coverage).
In Qt, **Business Operations > Sales** opens the customer's files under
`Sales\<Customer Name>` in the workspace document folder through the API. Open a private
copy, edit it and **Send Back Changes**. **Save As Copy** exports the saved Word notes or a
prefilled template. Before switching from [legacy Sales](./packages/master-front-end/README.md#sales-contact-documents),
[verify and copy the old folders](./docs/postgresql-server.md#copy-legacy-sales-files).
See its README for what it will eventually do, and
[ENTITY_KEYS.md](./libs/qms_common/ENTITY_KEYS.md) for the entity-key convention every module's
schema should follow once built.

See [ADR 0006](./docs/adr/0006-value-add-costing-and-quote-markup.md) for the value-add pricing
rule and legacy quote compatibility.
See [ADR 0007](./docs/adr/0007-purchase-stock-expense-requirement.md) for Purchase Stock's
required Additional Expense behavior.
See [ADR 0008](./docs/adr/0008-non-value-add-operation-expenses.md) for generated Additional
Expense rows linked to non-value-add operations.
See [ADR 0016](./docs/adr/0016-crystal-ball-part-history-and-projections.md) for how Crystal Ball
counts part history (PO quantity at PO receipt, plus stored pre-system yearly history).
See [ADR 0017](./docs/adr/0017-expense-purchases-and-filtered-reporting.md) for Expense Tracker's
actual-purchase model, decimal costing and consistent filtered overview/export behavior.
See [ADR 0018](./docs/adr/0018-finance-management-reporting-and-planning.md) for Finance's
management reporting, actual/forecast boundary and planning-only budget ownership.

Two design decisions worth knowing up front: **PO Builder is the front door for new work** — a
customer PO comes in, PO Builder records it and its ordered part/quantity/due-date lines; Job
Traveler then creates the Job (standalone, or batch-created from a PO's lines; an assembly line
also gets its component jobs), and Master
Schedule tracks each PO line from there through invoice and payment. Its blanket-closeout action
creates the final invoice and linked jobs; ordinary schedule edits only store a manual
status/comment or close finished lines - see
[ADR 0015](./docs/adr/0015-master-schedule-editable-fields-paid-and-closed-lines.md).
And **Invoicing is the last Job Pipeline step** — it picks one of PO Builder's saved purchase
orders and invoices some or all of its lines (supporting partial shipments across more than one
Invoice per PO), pricing each line from a matching Quote Builder quote line, to produce the
Invoice, Packing Slip, and Signature Page as one PDF (see
[TEMPLATE FILES/TD MANUFACTURING INVOICE BLANK.xlsx](<../TEMPLATE FILES/TD MANUFACTURING INVOICE BLANK.xlsx>)
for the shape this is modeled on).

## Optional assistant testing

The opt-in local Agent API and **Database > Start Assistant** support separately installed
assistants on a disposable training database. This is off by default and must not be enabled
against live shop data. See the [assistant setup and limitations](./packages/master-front-end/README.md#optional-assistant-integration-training-databases-only)
before pairing; some approved actions save a weekly material plan directly.

## Employee profiles and quote contacts

[Employee Registry](./packages/employee-registry/README.md) under Business Operations stores
employee identities, employment details, separate personal/work contacts, optional hourly/annual
pay and links to contracts/other documents. Quote Builder selects and saves a salesperson
per quote, remembering the last saved selection for new quotes. Quote letterheads combine
that employee's name and **work** cell/email with the mailing address and main phone in
Company Settings > Company Profile. Personal contacts never print and are not copied to work fields;
enter work contacts for existing employees to print those lines. Blank contacts leave no empty
line. Pay and files share database/folder access; this does not add restricted HR access,
attendance, payroll or logins.

## Time tracking

[Time Tracker](./packages/time-tracker/README.md) under Business Operations records multiple
manual start/end sessions per employee per day. A Sunday-first month calendar shows daily,
weekly and monthly hours; Clock-style hour/minute/AM-PM controls support arrows and typing.
Overnight sessions use explicit dates and split hours at midnight. Same-employee overlaps
are prevented. Notes, editing/deletion, timeout drafts and readable recovery exports are
included; this is hour tracking, not payroll or job costing.

## Getting started

Every PC uses the exact Python in [.python-version](./.python-version) (3.14.7; install the 64-bit
Windows installer from python.org) and the exact library versions in
[constraints.txt](./constraints.txt), so the tests and every release run the same software
(`tests\test_build_pins.py` fails on any difference; see packaging/README.md to upgrade one).
Each module is installed independently. From this folder, in this order (each package's local
dependencies come before it, so pip never looks for them on PyPI):

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\pip install -c constraints.txt -e .\libs\qms_common
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\customer-registry
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\employee-registry
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\time-tracker
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\metrology-library
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\material-certificates
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\tooling-library
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\part-builder
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\quote-builder
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\po-builder
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\job-traveler
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\material-planner
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\inspection-front-end
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\invoicing
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\crystal-ball
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\master-schedule
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\expense-tracker
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\ledger
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\finance
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\erp-api
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\master-front-end
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\master-qt
.\.venv\Scripts\pip install -c constraints.txt -e .\packages\server-setup
.\.venv\Scripts\python.exe -m pip install -c constraints.txt pytest zxing-cpp
```

Launch the Qt desktop with `open-erp-qt` (installing `master-qt` also installs the English
model for offline drawing OCR). Use `open-erp` for the legacy Tk client,
or launch a single module standalone with its own console script (`inspection-front-end`,
`metrology`, `part-builder`, `quote-builder`, `po-builder`, `job-traveler`, `customer-registry`,
`invoicing`, `master-schedule`, `crystal-ball`, `expense-tracker`, `finance`, `material-planner`, `tooling-library`) - see that module's README.
`open-erp-setup --demo` tries the Linux server's setup screens against a practice server
([server-setup](./packages/server-setup/README.md)).
Install `pytest` and `zxing-cpp` (tests use it to read back printed QR codes) into the local
environment as shown above to run the workspace test suite.

[Material Planner](./packages/material-planner/README.md), under Planning & Reports, replaces the
blank-order cut-list workbook. It lists PO lines with their Part Builder max cut and stock note,
lets you order and color-code them by material, remembers the material for each part, and totals the bars to order.

[Tooling Library](./packages/tooling-library/README.md), under Quality & Tooling, keeps a tool
catalog (cutters, holders, collets, inserts ... with several supplier prices each) and tool
assemblies built from it. Import a Fusion 360 `.tools` library to fill both; Fusion stays the master
for geometry while prices, suppliers, notes and added components are kept on re-import. Prints a
one-page bench build sheet per assembly. Its **Tooling Churn** tab stores reusable cutter/insert
wear profiles; Part Builder copies them and applies their usage percentages to its own summed
operation-type times, adding wear as a separate per-part charge without extra markup.

[Material Library](./packages/material-certificates/README.md), under Quality & Tooling,
indexes the PDFs already stored in `200 MATERIAL CERTS/<year>`. Register a PDF once and use
Quality Builder's **Choose from Library...** or scan a tag to link it to a job without copying
the PDF. The inspection workbook keeps the material details as they were when attached.
Existing cert files can be registered in place. Internal IDs distinguish repeated supplier cert
numbers. Database snapshots include registry metadata; back up the Document Folder separately
for the PDFs themselves.

For private-server workspaces, check the required API contract and features. Older v1 servers
still support invoice quantity checks, but batch traveler previews, conflict-checked
Finance scenario saves, Qt inspection jobs and plans, Shop Board documents, Document
Inbox, Part Builder's Save As drawing copies, Folder Cleanup, Crystal Ball pricing
reports and stock labels, and confirmed folder moves after renames require an updated server.
The Qt workspace chooser checks for published Windows updates before sign-in. Use **Check for
Updates...** there even if no workspace opens. After sign-in, **Help > Check for Updates...**
opens the **Updates & Troubleshooting** page. Setup does not update a development checkout.

On a private server, owners (setup administrators with Users & Permissions) manage
accounts and roles in **Administration > Users & Permissions**. Setup administrators
use **IT & Systems > Server Access** for sessions, history and connection codes.

On PostgreSQL, manual recovery snapshots contain only the database. The optional
[paired Linux backup](./docs/linux-server-install.md#optional-local-restic-backup) captures
the documents too. With [monitoring enabled](./docs/linux-server-install.md#optional-backup-status-and-retry),
setup administrators can click a status-bar warning at sign-in or open
**IT & Systems > Database & Backups > Backup Status** to check the last verified backup and off-site copy.
**IT & Systems > Server Health** shows the server's service, database, backups, disk,
certificates and connected PCs, plus load, CPU temperature, network and alerts from optional self-hosted
[Prometheus](./docs/linux-server-install.md#server-health-and-prometheus).
With the [optional Linux updater](./docs/linux-server-install.md#optional-server-updates),
setup administrators can approve compatible code-only releases in **Server Health > Server Updates**.
Installation requires exclusive access and a fresh verified backup of the database and documents.

Qt files receipts, credit memos, bank evidence and invoice payment documents through the
workspace API. Interactive reconciliation reports include verified copies in the export
folder you choose. **Database > Document Management > Document Inbox** can file scans to a part build, PO,
job or contact without a shared drive. It asks before recycling originals and keeps any
scan whose contents or filed copy changed.

In Qt, right-click a part in Master Schedule or Job Builder and choose **Open in Part Builder...**
to open that revision. On the [Shop Board](./packages/master-schedule/README.md#shop-board),
click a card to slide its details into view or drag it without opening the panel. **Drawing**,
**Traveler** and the card's PDF list open verified viewing copies through the workspace API.
No shared drive is needed. Use **Reload** to pick up new or changed PDFs.

In Qt Job Builder, **Batch Travelers + PDFs...** previews the open PO and generates traveler
PDFs for ready lines and manufactured components. Creating or updating a traveler also prepares
its inspection job. If QC has not finished the plan, production can still record material and
counts. Saving the plan or reopening the waiting job adds the first matching plan without
replacing an existing plan, measurements or production counts. Inspection
workbooks and new traveler folders use part + PO/release names, not quantity/due date, with
stable internal IDs preventing collisions. See [Quality Builder](./packages/inspection-front-end/README.md).

Qt Quality Builder opens and saves inspection jobs and reusable plans through the workspace's
API. **Load Job** and **Load Plan** browse that workspace's document folder. Use **Part Number**
to start from a saved part and make a working copy of its drawing. QC can edit plans, assign
images and fill waiting jobs without a shared drive. A measuring station can view the drawings
and images, record measurements and generate [inspection reports and asset lists](./packages/inspection-front-end/README.md#results)
the same way. The API files the PDFs beside the job; the PC gets verified copies in
`Downloads\Open ERP - Inspection Reports`.

In Qt [Invoice Builder](./packages/invoicing/README.md), **Gather Documents...** lets you
check whole categories or individual PDFs. **Combine and Open** saves a new version in the
ERP Document Folder and opens a verified copy in Downloads. Use **Saved Packets...** on the
invoice to resend the exact PDF without rebuilding it from today's files.

**Close Blanket...** also creates jobs/travelers for the quantities billed on the final closeout,
including assembly components, in the same transaction as its invoice. Use **Open Closeout Job...**
in Invoice Builder to print travelers, then attach material certificates and save inspection
reports in Quality Builder before gathering the closeout's document packet. Older closeouts
can create missing travelers without recreating their invoice. See the
[closeout workflow](./packages/master-schedule/README.md#blankets).

Quality Builder also supports **visual** Accept/Reject checks without equipment and **two-gauge**
height/indicator measurements with separate calibration evidence for both tools. Go/no-go and
visual checks may leave numeric limits blank. Update every PC that edits these workbooks before
using the new types or indicator fields; older versions do not preserve them. See the
[measurement workflows](./packages/inspection-front-end/README.md#visual-and-two-gauge-checks).

## Shared operational database and recovery

When Open ERP starts, its database picker lets you create a fresh SQLite database, browse to
an existing one (or drag the file onto the picker), or select a recent database. The selected SQLite file is the authoritative
operational store shared by the modules: Part Builder saves `part_builds`, ordered
`part_build_steps`, `part_build_expenses`, and Shop Rate/operation-ratio settings; Quote Builder
saves `quotes` and their `quote_quantity_tiers` with a foreign-key relationship to the source
part build; Metrology adds `inspection_tools` and `calibration_events`. The database is an
ordinary SQLite file that can be inspected with SQLite tools.

In Qt, **Database > Database & Backups** shows the current connection. In a local workspace,
**Recovery Snapshots** lists backups newest first and lets you create one on demand. Snapshots
are written beside the selected database in `<database-name>_backups/`; each contains a SQLite
database backup plus readable per-module JSON table exports. Prefer the intact SQLite backup
at startup. **Restore to New Database** rebuilds a new file from the selected snapshot's JSON
exports without changing the current database or snapshot.

SQLite administrators use **Backup Settings** to control automatic snapshots and retention.
With automatic backups enabled (the default), local Qt takes a snapshot on idle timeout.
Hourly and normal exit backups are features of the older Tk client. Extra backup destinations
are configured on the host, not in Qt. By default, retention
keeps every snapshot for 48 hours, then daily snapshots through 14 days, weekly snapshots through
8 weeks and monthly snapshots thereafter. Older redundant snapshots are pruned; manually named
snapshots are kept. Keep an independent backup, and back up the document folder separately.

JSON recovery also preserves suite metadata (including the original creation date and
document-root identity) and historical import audit records in `suite.json`. Legacy material
plan header customer IDs are retained when present. Schema migration records are regenerated
for the installed application, not copied from an old database. Older snapshots remain
supported, but cannot recover audit records or metadata they never exported; use their SQLite
backup for a complete original copy.

Restore builds a new file and refuses to overwrite an existing database. A failed rebuild
removes its incomplete output. Recovery snapshots do not contain external drawings, inspection
workbooks, certificates or Sales documents: back up those separately. A restored database
preserves document links, but a new computer may still need **Database > Document Management >
Locate...** to find the actual files.

For a PostgreSQL workspace, the offline [Owner Export](./docs/postgresql-server.md#owner-export)
copies current documents, builds a part-number index you can open without Open ERP, and
rebuilds single-user SQLite and readable JSON with their own document folder. This is a
private, unencrypted copy, not a scheduled backup.

The Qt startup chooser shows each opening step and retries temporary file, lock and local API
startup failures. A missing file or inconclusive check is not treated as corruption. Ready means
SQLite's read-only quick check passed, not a full business-data audit. Use **Copy Progress**
while waiting, or **Troubleshoot...** on the chooser or Help menu to check the selected file
or an update and copy a report without paths or raw logs. These checks cannot confirm cloud sync.
**Recover Database...** is available before opening anything: choose an intact SQLite backup
or JSON snapshot exports and an unused destination filename. A successfully recovered database
is checked before opening. A startup schema/preparation failure returns to the chooser rather
than closing the program.

For the current single-user workflow, the database stays on Google Drive: close Open ERP and allow
sync to finish before opening the same database at the other location. Never edit/open one SQLite
database from two computers at once through Drive sync. Keep an additional backup outside the
synced folder for important production data; sync is not a substitute for a separate backup.

Use one shared virtual environment for all modules, created at the root as shown above. Each
machine creates its own `.venv`.

## Running/debugging from VS Code (no packaging required)

Open [Open_ERP_v001.code-workspace](./Open_ERP_v001.code-workspace) and use the **Run and Debug**
panel (or press `F5`) - three configurations are already set up in
[.vscode/launch.json](./.vscode/launch.json):

- **Run: Master Front End (whole suite)** — the shell described above; this is what you'll use
  most of the time. It opens the shared database picker before showing the modules.
- **Run: Quality Builder (standalone)** — that module's screens in their own window, no shell.
- **Run: Metrology Library (standalone)** — same, for Metrology.

All three run straight from source using the shared `.venv` (see `python.defaultInterpreterPath`
in `.vscode/settings.json`), so you can edit a module's code and immediately re-run/debug it with
`F5` - no PyInstaller build or packaging step needed for day-to-day development. Packaging
(`packages/inspection-front-end/packaging/InspectionFrontEnd.spec`) is only for producing a
distributable `.exe`, not for testing changes.

As new modules move from placeholder to real, see
[master-front-end's README](./packages/master-front-end/README.md#adding-a-real-module-here-once-its-built)
for how to plug them into the shell.

## Adding a new module

1. Copy [packages/_module_template](./packages/_module_template) to `packages/<your-module-name>/`.
2. Follow the steps in that folder's `README.md`.
3. If it needs logic already used by another module, share it via [libs/qms_common](./libs/qms_common)
   instead of copy/pasting.
4. Add it to [master-front-end's module registry](./packages/master-front-end/src/master_front_end/module_registry.py)
   so it shows up in the shell's sidebar (a placeholder entry is enough to start).

## Running the whole test suite

Every package has its own `tests/`, runnable independently (`pytest` from inside that package's
folder). For package-based parallel runs, first open [tests/progress.html](./tests/progress.html)
in a browser, then run:

```powershell
.\.venv\Scripts\python.exe .\tests\run_parallel.py
```

The runner starts up to six areas at once, longest first; each runs its own tests sequentially in a
separate process and temporary directory. Every run records each test file's time in
`.pytest_cache\test-timings.json`. The next run uses those times to order the work and to split
`master-qt` and `erp-api`, once either takes longer than about three minutes, into groups that
run side by side (`master-qt-1`, `master-qt-2`, ...). A test file always stays whole, so the
server API tests are kept in one file per subject: `test_auth.py` for accounts and
`test_server_<subject>.py` for each group of server screens. Tk areas are never split: Tk tests
use real windows and keyboard focus. The dashboard shows each area's current test and
results, plus the ten most recent and slowest test timings. Logs are retained under
`.pytest_cache\parallel-runs`. A failed area remains failed even if a later rerun passes.
GUI tests can interfere across processes, so investigate parallel-only failures rather than
assuming they are harmless. Tests sharing process-wide state across different packages are
not exercised together by this runner.

Use `--workers 4` to reduce concurrency, or select specific areas:

```powershell
.\.venv\Scripts\python.exe .\tests\run_parallel.py --area master-qt --area erp-api
```

To run every package in the original single process, use `.\.venv\Scripts\pytest`.
[pytest.ini](./pytest.ini) includes `packages/`, `libs/` and the test-infrastructure checks
in `tests/`. `--import-mode=importlib` allows modules to share test filenames without collisions.
It also stops test files importing one another, so helpers shared by several test files go in
that package's `tests/support` folder, listed under `pythonpath` in pytest.ini (for example
[erp_api_testkit.py](./packages/erp-api/tests/support/erp_api_testkit.py)).

For a live progress bar, open [tests/progress.html](./tests/progress.html) in a browser and
add `--dashboard` to a full or targeted run:

```powershell
.\.venv\Scripts\python.exe -m pytest --dashboard -q
```

Leave the page open between runs. It shows the current test, elapsed time, counts and failure
positions, along with recent and slowest test timings. The percentage measures tests completed,
not tests passed. If there is no new test
event for a minute, check the terminal: the current test may still be running. No web server is
needed. Run one dashboard per checkout at a time; it publishes to `.pytest_cache/test-progress.js`.
Runs without `--dashboard` leave the display unchanged.

[conftest.py](./conftest.py) reduces SQLite disk-flush overhead only for disposable databases
under pytest's resolved temporary directory and explicit in-memory databases. External files,
URI connections and production application runs retain their normal settings. Transactions
and rollback remain tested; OS-crash durability is intentionally relaxed for disposable files.
For the full suite with normal SQLite durability:

```powershell
$env:OPEN_ERP_TEST_DURABLE_SQLITE = "1"
.\.venv\Scripts\pytest
Remove-Item Env:\OPEN_ERP_TEST_DURABLE_SQLITE
```

The erp-api server tests normally use SQLite. To run them on PostgreSQL instead, set
`OPEN_ERP_TEST_POSTGRESQL_BIN` to a PostgreSQL bin folder; see
[Testing on PostgreSQL](./packages/erp-api/README.md#testing-on-postgresql).

Tk tests must destroy the windows they create. After teardown, the test harness cancels timers
on destroyed roots, clears any destroyed default root and collects Tk cycles on the test thread
so a later background worker does not finalize them.
Unexpected native message/file dialogs fail tests rather than waiting for a person to
click. Tests expecting a dialog must supply their own response. Use a short local temporary
path with `--basetemp` when needed on Windows; deeply nested paths can exceed document-path
limits. Choose a dedicated disposable directory: pytest clears its basetemp before use.

## Working across two locations (git)

The code lives in a local git repository on each machine, not in Google Drive. Git keeps the
history; the shared SQLite database stays on Google Drive and is never committed.

- **Save points:** commit after each finished change (VS Code **Source Control** panel: type a short
  message, then **Commit**). Each commit is a snapshot you can return to, so there's no need for
  manual folder copies.
- **Switching machines:** the repository is on GitHub
  (https://github.com/tjd10684-bit/Open-ERP-DEV). **Pull** when you sit down, and **Push** (Sync
  Changes) before you leave. To set up a new machine: install Git for Windows, **Clone Repository**
  in VS Code, then create its `.venv` (see "Getting started"). If both machines changed the same
  file, git merges the changes line by line and only asks about real conflicts.
- **The repository is public.** Every push can be read by anyone. Use made-up customers, people
  and part numbers in tests, documents and examples (see `example_data.py`), and never paste
  anything from the live database into code, documents or commit messages. Spreadsheets and
  Word files count too: check their contents and their file properties (author, saved folder).
- **Releases** (installers and source zips) are published to
  [Open-ERP-Downloads](https://github.com/tjd10684-bit/Open-ERP-Downloads), which the app's
  update check reads; see [packaging/README.md](./packaging/README.md).
- **Never commit** the database, its `_backups` folder, `.venv/` or other generated folders.
  [.gitignore](./.gitignore) blocks them.
- **Each machine has its own `.venv`.** Create it with the install list in "Getting started". It
  embeds absolute Python paths, so it can't be shared. Every machine uses the same pinned Python
  and libraries; after a pull that changes `.python-version` or `constraints.txt`, update `.venv`
  to match (the test suite says what differs).
- **Database:** close Open ERP and let Google Drive finish syncing before opening the database at
  the other location. Never have the same database open on two computers at once.
- `docs/adr/` still records *why* significant decisions were made. Commit messages record *what*
  changed and when.

## Business data kept outside the repository

- A frozen copy of the project from before the move to git (2026-10-02) is kept privately on
  Google Drive. Its `data/legacy_part_sandbox/` holds real historical customer inspection
  PDFs/spreadsheets. They were deliberately left out of git and must never be added; they should
  eventually move to a proper document-control location.
