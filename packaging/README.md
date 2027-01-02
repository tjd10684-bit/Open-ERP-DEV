# Packaging Open ERP for other users

This folder turns the source tree into a Windows installer that coworkers can run without
Python or VS Code. The result is a per-user install (no administrator rights needed) of
`OpenERP.exe` with a Start menu shortcut, an optional desktop icon and an uninstaller.

The shop server is installed separately, from its own release tag with the kit in
[linux/](./linux). Follow the [Linux server install guide](../docs/linux-server-install.md).

| File | Purpose |
|---|---|
| `build.ps1` | One command that builds everything |
| `OpenERP.spec` | PyInstaller recipe: which packages, data files and icon to bundle |
| `launch_open_erp.py` | The exe's entry point (launches the Qt workspace chooser) |
| `OpenERP.iss` | Inno Setup script that wraps the build into `OpenERP-Setup-<version>.exe` |

## One-time setup on the build PC

```powershell
.\.venv\Scripts\python.exe -m pip install -c constraints.txt pyinstaller
winget install --id JRSoftware.InnoSetup -e
```

Install the suite's runtime dependencies in `.venv` (see the root README), including PySide6,
QtAwesome and `tessdata.fast-eng==1.0.0`. The installer includes the English OCR model for
Quality Builder. The build adds this checkout's package and library sources to `PYTHONPATH`.

Setup bundles the Python and libraries of the PC that builds it, so they are pinned: `.venv`
must use the exact Python in `.python-version` (the 64-bit Windows installer from python.org)
and the exact library versions in `constraints.txt`, PyInstaller included. `build.ps1` runs
`check_build_pins.py` first and stops, listing each difference, if this PC doesn't match;
`tests\test_build_pins.py` fails on the same differences. To upgrade a library on purpose,
change its line in `constraints.txt` (and in `linux\server-constraints.txt` if the server uses
it), run `.\.venv\Scripts\python.exe -m pip install -r constraints.txt`, then the full suite.

For the Qt pilot, use a training workspace and document copy; the chooser does not enforce that
selection. Validate each packaged build separately.

## Building a release

1. Bump the version in `packages/master-front-end/src/master_front_end/__init__.py`
   (for example, `__version__ = "0.4.8"`). That one value feeds the window title, Help >
   About, the exe's file properties and the installer name.
2. Run the full test suite, then **commit** (the source zip below is made from the last commit,
   so it must be the commit you are releasing).
3. Build:

   ```powershell
   powershell -ExecutionPolicy Bypass -File packaging\build.ps1
   ```

   Output: `packaging\dist\OpenERP\` (the program folder),
   `packaging\installer\OpenERP-Setup-<version>.exe` (the file you share) and
   `packaging\installer\OpenERP-contract-<n>.txt`, a small label naming the server contract
   this build uses (`erp_api.compatibility.CONTRACT`). Add
   `-SkipInstaller` to build only the program folder. These folders are git-ignored.

   Open ERP is licensed AGPL-3.0-or-later and bundles other open-source software, so the build
   also puts two files in the program folder, next to `OpenERP.exe`, where Help > About points:
   `LICENSE` (copied from the repository root) and `THIRD-PARTY-NOTICES.txt`, which
   `packaging/generate_notices.py` writes from the packages installed in `.venv`. If a bundled
   package has no licence text the build stops and names it; fix that (or add the text to the
   generator) before releasing. The installer has no click-to-accept page: the AGPL does not ask
   users to accept it to run the program.

   A full build then runs `packaging\make_source_zip.ps1`, which writes
   `packaging\installer\OpenERP-<version>-source.zip` with `git archive` from the commit you are
   releasing (`HANDOFF.md` is left out through `.gitattributes`). If you changed anything after
   committing it warns you. See "Publishing the source" below.
4. Check the build: `packaging\dist\OpenERP\OpenERP.exe --self-test`, then read the end of
   `%APPDATA%\Open ERP\logs\open-erp.log`. It should say `Self-test passed`. The
   self-test opens every module and makes a PDF with barcodes, reads it back, writes an Excel
   file and loads drag and drop, all against a temporary database that is deleted afterwards.
   Your real data is never opened. The exe's exit code is 0 for pass and 1 for fail.
   This is the legacy Tk self-test; it does not validate the Qt client or start measurement
   helpers. Separately verify Qt startup and workflows on a training workspace, and test adding a trusted
   module zip, opening its setup and capturing a simulator reading in the packaged
   app, using isolated module settings rather than real instrument links.

If the self-test reports `No module named ...`, a library is loading code PyInstaller could not
see. Add it to `hiddenimports` in `OpenERP.spec` (for example
`collect_submodules("reportlab.graphics.barcode")`) and rebuild.

## Giving it to a coworker

### Windows 0.6.2

**Windows only; no server change.** API contract 2 is unchanged, so servers on 0.5.3 or 0.6.1
keep running. Update PCs the same way as 0.6.0 below. After a server switches to a different
workspace, the chooser now offers **Reset Workspace**: it clears only that server's saved
workspace ID and keeps its certificate. **Forget Server** beside the address removes the whole
saved server. Publish with `--latest=false`, like 0.6.0 and 0.6.1.

### Open ERP 0.6.1

**Existing Linux servers stay on 0.5.3.** API contract 2 is unchanged, so no server restart.
Update the PCs the same way as 0.6.0 below. The Windows change is the QR code on
**IT & Systems > Server Access > Connection Code** for the Android app.

- **New servers** clone `v0.6.1` and install with the
  [setup screens](../docs/linux-server-install.md#quick-way-the-setup-screens). A 0.5.3 server
  can take them with the [manual update](../docs/linux-server-install.md#manual-server-update).
- **Android testers** download `OpenERP-Android-0.1.0.apk` from the release on the phone and
  follow [clients/mobile](../clients/mobile/README.md#installing-a-tester-build). A phone with a
  development build uninstalls it first (different signing key).
- The APK is an extra asset with its own line in `SHA256SUMS.txt`. Windows and the Linux
  updater pick assets by name, so it doesn't affect them.

### Windows 0.6.0

**Keep Linux on 0.5.3.** This desktop-only release uses API contract 2 and needs no
server restart. Back up the database and documents, save work and close the Windows app.
Update PCs sharing inspection workbooks together.

- On 0.5.3, choose **Check for Updates...** before sign-in or in a private-server workspace.
  For an older local workspace check that still reports 0.5.3, use the
  [Windows release](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.6.0).
- Owners manage accounts and roles in **Administration > Users & Permissions**.
  **IT & Systems > Server Access** has sessions, history, connection codes and restricted
  account controls for setup administrators without owner rights.
- **Server Health** and **Updates & Troubleshooting** are workspace pages. Use **Help >
  Check for Updates...** for Windows, not the Linux **Server Updates** drawer.

### Version 0.5.3

**Back up the database and document folder separately, save your work and close Open ERP.
If you use a private server, [update it manually](../docs/linux-server-install.md#manual-server-update)
first, then update the desktops.** API contract 2 is unchanged. The desktop checks for the
new server features before offering them. The 0.5.0 precautions below still apply to 0.4.x.

- **Company Settings** brings together the company profile, quote and To Do messages,
  business defaults and session timeout. **Preview Quote** shows unsaved changes in a
  separate sample window without making a PDF.
- **Document Management** puts the folder status above Document Inbox and Folder Cleanup.
  For one eligible orphan at a time, **Rebuild Part...** reconnects the existing folder
  and drawings to a blank part revision. Re-enter the manufacturing steps in Part Builder.
- Local **Users & Permissions** is now a workspace page. **Database & Backups** shows the
  current connection, recovery snapshots and the backup settings or status you can use.
- **Check for Updates...** works on the workspace chooser before sign-in. If the server
  is unavailable, only releases with the current desktop contract are offered. Windows
  Setup does not update Linux or a Git checkout.
- **Server Health > Server Updates** lets a setup administrator approve future compatible
  releases after [one-time Linux setup](../docs/linux-server-install.md#optional-server-updates).
  It requires other sessions to sign out and a fresh verified database-and-documents backup.
  Rehearse the process on a disposable Linux server before relying on it.

### Version 0.5.2

A bug fix for servers using Prometheus. The training server's Prometheus (Ubuntu's package)
refused 0.5.1's network errors query, and one refused query turns Load, Network and Alerts
"Unavailable" in Server Health. 0.5.2 asks for it in a form Prometheus accepts, and a
refused temperature, network or uptime reading now just leaves that reading out. The
NetworkErrors alert rule had the same problem: after updating the server, re-copy the alert
rules ([Updating Open ERP](../docs/linux-server-install.md#updating-open-erp)). Nothing else
changes; the 0.5.1 notes below still apply.

### Version 0.5.1

**Back up the database and document folder separately and close Open ERP before
installing. Update the server first if you use one.** API contract 2 is unchanged, so 0.5.0
and 0.5.1 servers and desktops work together, and nothing in the database changes.

- **More in Server Health.** Server load adds the CPU temperature (needs a look at 85 °C,
  a problem at 95 °C) and how long the server has been up. A new **Network** tile shows
  traffic in and out and any network errors in the last hour. Three new alert rules warn
  about a hot CPU and repeated network errors. These come from the server: update it and
  re-copy its Prometheus alert rules
  ([Updating Open ERP](../docs/linux-server-install.md#updating-open-erp)); 0.5.0 desktops
  then show them too.
- **Server Health layout.** Seven tiles in two rows. **Alerts** and **Connected devices**
  are drawers below them with scrolling lists; a blinking symbol on the closed Alerts drawer
  means an alert is firing. The Connected Devices tab is gone: **Sign Out Selected...** is in
  its drawer.
- The 0.5.0 precautions below still apply when updating from 0.4.x.

### Version 0.5.0

**Back up the database and document folder separately, save your work and close Open ERP
before installing. Update the server first if you use one, then update every PC sharing a
workspace together.** The API contract is now 2: a 0.5.0 server refuses 0.4.x desktops and
offers them the update, and a 0.5.0 desktop asks for a server update on a 0.4.x server.
Desktops signed in to a 0.4.x server are not offered 0.5.0 until the server is updated.
0.5.0 upgrades desktop sign-in roles (access schema 2) and server accounts (`erp_auth`
schema 5) the first time it opens them. After that, 0.4.10 stops with "This database was
upgraded by a newer version of Open ERP", so don't go back without restoring the backup
taken before the upgrade. Try the changes on a training copy first.

- **Standard, editable roles.** Eleven starting roles in one list shared by desktop
  sign-in and server accounts. Change them or add your own in **Users & Permissions >
  Roles** on a PC, or **Server Accounts > Edit Roles...** on a server. A person may hold
  several roles. New permissions: **Prices**, **Make changes** (without it a role is
  view-only) and **Everyone's time**. Everyone keeps their current role; every role gets
  Make changes, roles with the full Master Schedule get Prices, and roles with Users &
  Permissions get Everyone's time. Changing a role signs its people out of the server so
  their new access applies at once. See
  [ADR 0030](../docs/adr/0030-standard-editable-roles.md).
- **Server Health.** Setup administrators get **IT & Systems > Server Health...**: eight
  checks (service, database, backups, load, alerts, disk space, certificates, connected
  devices) and a **Connected Devices** tab that can sign a PC out. Load and alerts need
  the optional Prometheus install in
  [the server guide](../docs/linux-server-install.md#server-health-and-prometheus); the
  other checks work without it. Alerts show only in Open ERP.
- The 0.4.10 and 0.4.9 precautions below still apply when updating from an earlier version.

### Version 0.4.10

**Back up the database and document folder, save your work and close Open ERP before
installing.** Try the changes on a training copy. Update shared workspaces together,
server first. The database schema and API contract (1) are unchanged from 0.4.9.

- **Administration** puts document tools and shop settings in the sidebar for the
  Admin business role. **IT & Systems** gives setup administrators shortcuts to
  server accounts, backups, updates and troubleshooting. Local administrators and
  server accounts with both grants see both groups. The Database and Help menus
  still work. Opening a shortcut keeps your current page and navigation history.
- **IT-only sign-in.** A server setup administrator with **No role** can sign in
  without access to business screens. The 0.4.10 server lets that account read
  the shop's idle timeout, not change it. On a 0.4.9 server the desktop warns and
  locks an IT-only session after five idle minutes.
- The 0.4.9 precautions below still apply when updating from an earlier version.

### Version 0.4.9

**Back up the database and document folder separately, save your work and close Open ERP
before installing. Update the server first if you use one, then update all PCs sharing a
workspace together.** Material Recall adds a table to the workspace, and 0.4.8 can't tell
that a newer version upgraded it, so don't go back to 0.4.8 on a workspace 0.4.9 has
opened. Use only one PC at a time for a shared SQLite file, and let Drive finish syncing
before switching PCs.

- **Material Recall.** In Material Planner, scan or choose a Material Library certificate to
  list every job that used it: Quality Builder jobs, saw scans and planned material, one row
  per job, with the job and the certificate PDF a click away. Quality Builder's **Save Job**
  records each job's certificate; **Rebuild Index** reads older job workbooks once.
- **Documents are filed for you.** Quotes, cut sheets, tool build sheets, invoices, packing
  labels, travelers and document packets are made by Open ERP and saved in the document
  folder. If that folder can't be used, you may save an unfiled copy on your PC instead.
  Material labels are filed in a Labels folder beside their certificate.
- **Another customer's part.** Quote Builder and PO Builder explain why a part build from
  another customer can't be used, and offer to switch the record's customer while it has no
  lines.
- **Private server pilot, not for production.** Signed in to a server, the PC no longer needs
  the shop's document folder for Quality Builder jobs, certificates, inspection plans and
  reports, Shop Board documents, PO and Finance files, the Document Inbox, Part Builder's
  **Save As** drawing copies, Folder Cleanup, Crystal Ball reports, calibration PDFs and Sales
  documents. The server and the PC also check each other's version at sign-in: an older PC is
  offered the update, and a PC newer than its server offers to install the release that
  matches it. Administrators see which newer versions tried to sign in. Read
  [Updating Open ERP](../docs/linux-server-install.md#updating-open-erp) first.
- The 0.4.6 precautions below still apply.

### Version 0.4.8

**Back up the database and document folder separately, save your work and close Open ERP
before installing.** Try these changes on a training copy. Update PCs sharing a workspace
together. This desktop update does not change the database schema from 0.4.7.

- **Connection codes for the private server pilot.** A new PC no longer needs the shop's
  certificate installed by hand. An administrator opens **Database > Server Accounts... >
  Connection Code...** and sends the code. On the new PC, choose **Connection Code...** on the
  workspace chooser's **Private Server** tab, paste the code, choose **Check Code**, then sign
  in with your own username and password. Open ERP trusts the shop's certificate for that
  server only, not for all of Windows. **Update the server to 0.4.8 first**: an older server
  answers "can't hand out its certificate yet". See steps 9 and 13 of the
  [Linux server guide](../docs/linux-server-install.md).
- The 0.4.7 and 0.4.6 precautions below still apply, including one PC at a time for synced
  SQLite workspaces.

### Version 0.4.7

**Back up the database and document folder separately, save your work and close Open ERP
before installing.** Try these changes on a training copy. Update PCs sharing a workspace
together. This desktop update does not change the database schema or API from 0.4.6.

- **Shop Board.** Click a card near the right edge. Details slide in beside the board and
  the selected column stays in view. Drag a card without first clicking it: the panel
  does not open or switch cards. Press **Esc** or close the panel for the full board width.
- **Open in Part Builder...** With Part Builder access, right-click a part in Master Schedule
  (By Job, lines and components under By PO, or Blankets) or Job Builder (PO Lines or a
  manufactured component). Check the revision, then use **Back**. A right-click in Job
  Builder keeps the current review and any pending component edits.
- The 0.4.6 precautions below still apply, including server-first upgrades for the private
  server pilot and one PC at a time for synced SQLite workspaces.

### Version 0.4.6

**Back up the database and document folder separately, save your work and close Open ERP
before installing. Update the server first if you use one, then update all PCs sharing a
workspace together.** Try the changes on a training copy. Use only one PC at a time for a
shared SQLite file, and let Drive finish syncing before switching PCs.

- **Stored files.** Try Manufacturing Drawings in Part Builder, Customer Documents in PO
  Builder, Job Documents and Employee Files. **Open** works on a copy. Save in the other
  program, return to Open ERP and choose **Send Back**. If the stored file has changed,
  **Add As New File** keeps both versions. **Remove Selected...** and replacements in these
  lists put the previous file in a 90-day recycle area. Recovery is manual for now.
- **Document packets.** Job Builder and Invoice Builder group PDFs by category. Invoice
  Builder keeps earlier combined packets under **Saved Packets...** and opens a verified
  Downloads copy. Job Builder still asks where to save.
- **Private server pilot, not for production.** The four lists above use the server's
  document folder and your account permissions. Older desktops can sign in but still look
  for local files. Other workflows, including generated PDFs and inspection workbooks, still
  need local files. Database backups do not include documents. See the
  [Linux server guide](../docs/linux-server-install.md) before updating.
- The earlier workbook upgrade precautions, known limitations and rollback guidance below
  still apply.

### Version 0.4.5

**Back up the database and document folder, close Open ERP, and update every PC sharing a
workspace together.** Older editors can discard the new drawing callout fields when saving an
inspection workbook. If an older updater does not start Setup, download `OpenERP-Setup-0.4.5.exe`
from the [release page](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.4.5)
and run it manually. The updater fixes take effect once 0.4.5 is installed.

- **Workspace and update help.** Opening a local or Google Drive workspace shows timed steps
  and retries temporary connection problems. Use **Troubleshoot...** on the chooser or Help
  menu to check the file or update, open logs and copy a report. This does not confirm that
  Drive has finished syncing. Wait for sync and use only one PC at a time for a shared file.
  Updates retry interrupted transfers, avoid a second close prompt and check the installed
  version on the next launch.
- **Quality Builder.** Edit Characteristic keeps the drawing text, shows limits for common
  tolerances and selected ISO fits, and has a symbol picker and image and PDF controls.
  **Scan Callout...** reads just the selected box, using offline OCR for image-only drawings.
  Verify digits, signs, units and limits against the drawing before accepting. In Process
  filters gauges by known equipment category.
- **Order and job workflows.** PO and invoice tables share column layouts and show part
  descriptions. Job Builder previews a whole PO in **Batch Travelers + PDFs...**. The saw
  can record production and material before QC adds the first plan. Quality Builder's
  **Save Job** preserves that work. Planning, traveler reviews and simultaneous saves have
  additional consistency checks.
- **Private server pilot, not for production.** The source archive includes the Linux install
  kit. Administrators can manage **Server Accounts...** from a desktop. Update the server
  first, then all desktops to the same version before using them together. The desktop does
  not yet warn about every mismatch.
- The 0.4.2 known limitations and rollback guidance below still apply.

### Version 0.4.4

PO quantity changes, a reworked workspace chooser and groundwork for the shop server.
**Back up the database and document folder before installing.** Update every PC sharing a
workspace together: Change Quantity adds a history table (PO Builder schema 10) that 0.4.3
ignores, so a PC still on 0.4.3 could overwrite a recorded quantity change.

- **Change Quantity on PO lines.** PO Builder's line actions and right-click menu offer
  **Change Quantity...** for one or several lines at once (all or none). Prices are kept, a
  line never goes below what has shipped or been invoiced, and each change is recorded with
  its evidence.
- **PO windows filter by customer.** Every window that chooses a PO or PO line has a Customer
  drop-down beside Search and remembers the customer last picked until the workspace closes.
- **Employee Registry layout.** The profile is grouped into boxes under a header, and the
  employee's files are in a **Files** drawer that slides in from the right edge.
- **Choose Workspace window.** Employee # comes first, then a list of workspaces by file name
  with the full location underneath; double-click opens one, and right-click **Remove from
  List** drops it from the list without touching the file. **Open Existing...** finds a file,
  and its arrow holds **Create Local Workspace...** and **Example Workspace...**. The window
  now has its own taskbar button, so it is easy to find while it waits.
- **Private server pilot (not for production).** On a private server every desktop screen and
  the Database menu's settings, document and backup commands open according to the account's
  role; Shop Floor does not see prices, costs or contact details, and every save is audited.
  For the planned Linux server, the server can sign in to PostgreSQL through its Linux
  account without a stored password, `python -m erp_api.server_database save` saves the
  server's connection, and `python -m erp_api.server_migration check|move <file>` moves a
  desktop workspace's database into an empty server database. None of this has run on the
  shop's server yet; documents are not moved.
- The 0.4.3 and 0.4.2 notes below still apply, including the known limitations and the 0.3.0
  rollback.

### Version 0.4.3

A fix release for opening workspaces from Google Drive.
**Back up the database and document folder before installing.** Update every PC sharing a
workspace together.

- **Google Drive workspaces open again.** Opening a workspace on Google Drive or another synced
  folder could stop with **Not checked: interrupted**, because the damage check before opening
  gave up after 10 seconds while the file was still downloading. The check now finishes before
  the workspace opens, and damaged or missing files are still refused. The first open of a file
  Drive has not downloaded yet can take a few minutes.
- **Phone material-tag scan at the saw (private server pilot).** A signed-in Shop Floor, Office
  or Admin account can scan a job's traveler and material tag from a phone and attach the tag to
  the job. The server re-runs Quality Builder's checks and records who attached it, when, and
  which checks passed. Quality Builder then fills **Scan Material Tag** with it; **Use Tag**
  remains the only way into the inspection workbook. A linked certificate cannot be deleted, and
  correcting or removing a link is not built yet. This adds a table to the workspace (Material
  Certificates schema v6) that 0.4.2 ignores.
- **Guided Tour.** Getting Started, Job Pipeline and Quality Builder show the Qt client; the
  other pages and the tester checklist are marked Legacy Tk.
- The 0.4.2 notes below still apply, including the known limitations and the 0.3.0 rollback.

### Version 0.4.2

The Qt desktop client is now published as the standard update-check release.
**Back up the database and document folder before installing.** Update every PC sharing
inspection workbooks together.

- **Safer PO and Invoice edits.** A save checks its original record and its write together.
  If another user has changed or deleted it, the save is refused and your edits stay open
  for review instead of overwriting newer work.
- **Production counts and material history.** Quality Builder stores the material details
  attached to a job and optional parts-cut and finished-piece counts in the inspection
  workbook. Older editing clients may discard these new workbook columns if they save it,
  so upgrade all clients that edit the same workbooks together.
- **Part search across the Job Pipeline.** Six Qt saved-build pickers now share ranked,
  customer-aware search; Part, Quote and PO Builder also suggest saved revisions as you type.
- **Material Library and Metrology.** Material classifications and dependent subclasses,
  filters and search; searchable material selection in Quality Builder; and text/category
  filters for Metrology.
- **Quote and layout improvements.** No Quote reasons now prompt reliably, including when
  entering a zero price. Quote Builder's part and quantity panes start at equal widths.
- The title bar identifies the installed release version and workspace.
- **Known limitations.** Some Tooling Library drafts can still be lost at timeout or overwrite
  newer edits during recovery. Some unsupported screens or dialogs may be discarded at timeout.
  Guided Tour is being refreshed in stages: Getting Started, Job Pipeline and Quality Builder show
  Qt; remaining pages and the tester checklist are marked Legacy Tk. Measurement modules must be
  verified with isolated settings and a simulator before connecting real equipment.
- Run the self-test with `packaging\dist\OpenERP\OpenERP.exe --self-test`. It checks legacy
  Tk modules; it is not a Qt workflow test. Validate the packaged Qt client on a backed-up,
  disposable workspace before wider deployment.

Installing 0.3.0 again remains the rollback path. The 0.4.x Shop Board adds the Invoiced
column, which 0.3.0 does not interpret as 0.4.x does. Do not share one workspace between
0.3.x and 0.4.x clients; roll back or upgrade all shared-workspace PCs together.

### Version 0.4.1 - early-access pilot update

- **Fixes from owner testing.** Invoice Builder's **Mark Paid...** opens again (it crashed in
  0.4.0). Part Builder's Customer list shows the active Contact Registry customers. Renaming a
  saved PO or part no longer fails to move its document folder while the file list loads.
- **Scrolling is safe.** Drop-downs and number boxes ignore the mouse wheel until you click
  into them, so scrolling a page no longer changes their values.
- **Quality Builder Job Info.** Job and Material sit side by side, and Inspection Date is a
  date picker that saves to the loaded job.
- **Shop Board job tags.** Right-click a card in Complete, Invoiced, Delivered or Paid and choose
  **Print Job Tag...** for the line's packing label, with an editable quantity. The PNG and PDF
  are saved in **Downloads / Open ERP - Job Tags** and the folder opens.
- **Rolling back.** Installing 0.3.0 again works with the same workspace. 0.4.x adds an
  **Invoiced** Shop Board column that 0.3.0 treats as an ordinary column, so don't share one
  workspace between 0.3.0 and 0.4.x PCs.
- **Offered by the update check.** Published as a manual-download pre-release on 2026-12-21
  and made the latest release on 2026-12-22, so 0.3.0 and 0.4.0 installs are offered it. Its
  notes no longer limit it to training data; back up the database and documents before
  updating. The 0.4.0 known limits below still apply.

### Version 0.4.0 - early-access pilot

- **Qt desktop.** The workspace chooser opens the Qt interface for the builders, schedule,
  shop board, inspection, planning, finance and registry workflows.
- **Training data only.** Select a training workspace and a copy of its document folder; the
  chooser does not enforce this. Back up the database and documents before testing.
- **Known limits.** Unsupported screens or dialogs and Tooling Library work may be lost at
  idle timeout. Some recovered Tooling drafts can overwrite later edits; PO and Invoice
  stale checks are not atomic. The Agent API commands and some other actions remain disabled.
  Private-server workflows are limited, and the guided tour still shows Tk screenshots.
- **Measurement modules.** Verify setup and a simulator reading with isolated module settings
  before using any real instrument.

### Version 0.3.1

- **Private server pilot.** Shop Floor accounts see Calendar and Shop Board without prices
  or comments. Office and Admin accounts can also update Schedule status and comments and
  close or reopen lines. Other business screens remain unavailable in the server pilot.
- **Server sessions and audit history.** Lock or switch users from the workspace. Setup
  administrators can revoke other sessions and review recent changes. Supported database
  edits commit with their audit entries; server-requested backups are withdrawn if audit
  recording fails. This is still a private pilot, not a production multi-user rollout.
- **Local workflows.** Change due dates on several PO lines at once, keep the API responsive
  through transient connection errors and open menus, and use the optional local assistant
  to list and open supported files in saved record folders on training workspaces.
- Take a Recovery snapshot and test the update on an example or training workspace first.

### Version 0.3.0

- **Screens now run through the Open ERP API.** Open ERP starts a private API on this PC
  (reachable only from this PC, with a new random key each start) and every module's main
  workflows read and save through it. This is the groundwork for a shared shop server; for a
  single PC, things should look and work the same. If something misbehaves, set
  `OPEN_ERP_API=0` before starting Open ERP to use the old direct database access, and tell us
  what happened.
- **Workspace identity.** Each database now has a stable workspace ID. The startup picker labels
  local and example workspaces. **Copy as New Workspace...** makes an independent copy with a
  fresh ID; if two saved files share an ID, Open ERP asks whether the file is a separate copy
  or a move/restore.
- **Server Workspaces... (setup pilot).** Connect to a private HTTPS Open ERP server and sign in
  with a server account. Only the server address and workspace ID are saved. Administrators get
  a first-run panel for the company profile, shared-document and backup checks and account
  setup. Business screens stay locked on servers until per-user permissions are added.
- Take a Recovery snapshot before updating and update every PC that shares a database. Try the
  update on an example or training database first.

> **Optional support files:** P-touch label layouts and 3D-printable trade size 3 tag
> models are available from
> [Open-ERP-Label-and-Tag-Support-Files.zip](https://github.com/tjd10684-bit/Open-ERP-Downloads/blob/main/support-files/Open-ERP-Label-and-Tag-Support-Files.zip).
> They are not required to install or use Open ERP.

### Version 0.2.23

- **Finance > General Ledger.** Review the trial balance, cash-basis profit and loss,
  balance sheet, cash flow, accounts payable aging and account detail. Export reports to PDF.
- **Cash postings and corrections.** Preview source-based postings in date order before
  confirming them. Unverified receipts go to a separate clearing account; unresolved items
  stay in review. Post balanced manual journals and correct posted entries by reversing them.
- **Accounts payable.** Mark a purchase **Track as bill in Accounts Payable** and optionally
  enter a due date. Only marked bills appear; confirmed payments reduce their balance.
- **Opening balances and month close.** Enter and preview verified opening balances as of
  January 1, 2026. Leave unknown balances blank. Close a month only after statements are
  verified, reviewed and balanced, with reconciliation and posting checks complete.
  Only administrators can reopen a month.
- **Reconciliation > Bank Rules...** Payee hints pair distinctive bank text with a supplier or
  customer. Dashed blue suggestions match on amount; solid blue suggestions also match the
  payee. Every link still requires confirmation. Posting account rules are separate and only
  suggest an account in the cash-posting preview. No business-specific hints are shipped.
- **Out-of-date synced copy check.** Open ERP now records which PC last saved the database
  (inside it and in a small `.open-erp-stamp.json` file beside it). If a PC starts with a copy
  Google Drive has not finished updating, it shows **Database Copy Is Out of Date** with
  **Retry**, **Exit** or **Open Anyway** (type OPEN) instead of opening and overwriting newer
  work. A second small file warns when the database is already open on another PC. Every PC
  must run 0.2.23 for the check to work; install this version on each PC directly from the
  download page before opening the database there.
- **Blanket closeout jobs.** Closing out a blanket with a closeout invoice now creates the linked
  job and traveler together, keeps the billed quantities, supports relinking historical
  closeouts, and includes them in final packets.
- **Inspection and search fixes.** Final inspection resumes from its recorded progress and
  finishes queued saves before closing. Search suggestion lists stay on the current monitor as
  windows move, resize or hide.
- **Time Tracker week numbers.** Each week total shows its week number (Sunday-Saturday,
  week 1 contains January 1, as in Excel WEEKNUM and Outlook); the selected-day line names it.
- **Date pickers.** Every **Choose...** date calendar starts on Sunday (PO Builder and Quote
  Builder used a separate Monday-first calendar). Inspection Job Info's **Inspection Date**
  has a new **Choose...** calendar button.
- Take a Recovery snapshot and back up the document folder before updating. Update all PCs
  sharing a database before using the new finance and period-close features. The update adds
  finance tables without posting transactions or entering balances automatically. Try the new
  workflows on an example or training database first.

### Version 0.2.22

- **Crystal Ball Pricing.** Select a part on Projections, then open Pricing to compare
  its current saved build cost with the selected year's weighted selling price and an
  editable what-if price. Both boxes show profit per part and margin. Build steps follow
  traveler order, including minutes and cost; the compact PO table and yearly chart show
  selling prices and price minus current build cost. Save dated PDF/JSON snapshots without
  changing quotes, orders or builds.
- **Consistent inflation planning.** The Nominal / CPI-adjusted pill uses Rankings' CPI-U
  rules. Proposed pricing adds a 3% planning allowance to build cost when CPI is on;
  headings name the adjustments. Rankings uses the same pill control.
- **Quote Builder.** Quantity & Pricing adds a color-coded Margin column, including
  each tier's outside-service cost. Enter in Quantity adds a line and clears the box.
  Ctrl/Shift selection can remove or restore calculated prices on several quote lines;
  Markup Reference stays visible on smaller windows.
- **Shop-wide margin limits.** Administrators set Red below and Green above under
  **Database > Margin Colors...** (defaults 25%/50%). Colors stay fixed. Local open
  screens recolor immediately; other PCs use the limits on the next quote open/new
  or Pricing load. Saved Pricing reports record the limits used.
- Pricing prefers an active build over an obsolete duplicate. Saving a record no longer
  offers a folder rename onto another existing folder.
- Updated user guide, READMEs and guided tour, including the new Pricing page. No database
  schema migration; margin limits use existing shared settings. Update PCs to 0.2.22 for
  consistent margin colors. Existing backup and SQLite single-writer precautions still apply.

### Version 0.2.21

- **Close Blanket.** On Master Schedule's Blankets tab, select a blanket and choose
  **Close Blanket...** when it ends with parts never released. The preview lists each part's
  blanket quantity, released quantity and the unreleased remainder, billed as shipped at the
  blanket PO line price; open releases are named but invoiced separately. **Create Closeout
  Invoice** saves one closeout invoice per blanket PO and opens it in Invoice Builder, which
  prints **CLOSEOUT INVOICE** with every release listed. A blanket closes out once; nothing
  left to bill gives a $0 closeout saved as paid.
- Afterwards the blanket's remaining quantity is 0, PO Builder refuses blanket changes and new
  or increased releases, and Finance counts the closeout as revenue instead of forecasting the
  remainder. Closeout invoice lines are fixed; date, terms and Attn can still be edited.
- **Shop Board Finish through** now lists the remaining operations (Op number, work center
  and operation) plus **Complete**: click where the card goes and confirm, instead of typing a
  step number.
- Updated user guide, READMEs and guided tour. Invoicing adds a closeout table (schema v6).
  **Update every PC that shares the database before closing out a blanket**: earlier versions
  do not know about closeouts and would still show and release the remainder.

### Version 0.2.20

- **Optional assistant integration, for training databases only.** Open Master Schedule
  once, then **Database > Agent API...** to review the selected database and pair a trusted
  assistant. **Start Assistant** launches a separately installed compatible program;
  **Assistant Program...** remembers its launcher on this PC. No assistant or model
  subscription is bundled. The API is off by default and cannot verify a database is a
  training copy; do not enable it against live shop data.
- With the corresponding module permissions, assistants can query production data, part
  routing, contacts, record timestamps and nonfinancial Crystal Ball projections; find
  repeatedly ordered parts; open modules and saved records; and select saved quote/invoice
  PDFs in Explorer. Returned data may go to the assistant's selected AI model.
- **Explicit edit workflows.** Build-step proposals require review in Part Builder and a
  separate Part Builder Save. Adding open PO lines to a weekly Material Planner plan saves
  directly after approval in the assistant's chat. Both explicit and legacy blanket balances
  are excluded. Requests wait for modal editors, preserving the record being edited.
- Ordered-together searches use bounded work and faster group filtering; overly broad
  requests fail clearly instead of running unchecked. Pairing is one-time and temporary;
  closing Open ERP or stopping the API revokes access.
- Updated user guide, READMEs and guided tour text. No database schema change; PCs can
  update in any order. Existing SQLite/synced-folder single-writer precautions still apply.

### Version 0.2.19

- **Part Builder Save As.** Right-click **Save** and choose **Save As...** to copy the open
  build's customer, description, build steps, expenses, tooling churn and assembly settings
  (including unsaved edits) to a new part number and revision, for quoting families of
  similar parts. The original build is unchanged; the copy is saved as Active. An existing
  customer/part/revision is never overwritten. **Copy manufacturing drawings** is off by
  default; other documents and inspection plans are not copied.
- Updated user guide and guided tour text. No database changes; PCs can update in any order.

### Version 0.2.18

- **Blanket release prices.** In PO Builder, a **Release** line for a selected **Parent
  Blanket** now fills **Unit Price** from the matching blanket line (same customer, part and
  revision): its saved price, or else the quote for the blanket's original quantity. If the
  blanket has no price, the usual quote lookup for the release quantity applies, or the box
  stays blank. Earlier release overrides are never copied. The price can still be typed over or
  cleared; with a blanket price, changing the release quantity keeps that choice. Lines already
  added keep their price.
- Updated user guide and guided tour text. No database changes; PCs can update in any order.

### Version 0.2.17

- **To Do repair.** Multiple due lines on one PO no longer interrupt startup or Refresh
  with "Item ... already exists", so invoice and quote reminders finish loading. Each PO
  line remains separate and opens its parent order.
- **Calendar.** The **PO Due / Invoice Due / Quotes** pill switches between production,
  expected payments and open, sent quotes on their next follow-up date. Quotes support
  customer/search filters, hover details and right-click follow-up/open actions, respecting
  salesperson permissions. Shop Floor does not load or expose quotes.
- **Company application icon.** Under **Database > Company Profile**, use the report logo
  or another PNG/JPEG, drag/resize a square crop and check small-icon previews before Save.
  The original artwork and report logo stay unchanged. The icon is shared by the company
  database and used by running windows/dialogs; installed EXE/shortcut branding stays standard.
- **Refreshed examples.** New sample databases include nested assemblies with all three
  pricing policies, component jobs/readiness, owner-funded purchases, a supplier credit and
  CSV-only interim bank activity. Their fictional timeline moves forward when opened, keeping
  unfinished seeded production from aging into overdue work. Real and older unmarked databases
  are never opted in automatically. To get the new examples, back up practice work, then choose
  **Example Database...** at startup and replace the old sample copy.
- **Safer Part Builder edits.** A stale editor cannot silently overwrite a newer save or
  status change. Reload the part and reapply the changes when a conflict is reported.
- **PostgreSQL groundwork only.** Connection targets, credential-vault support and driver
  adapters are included for future development. SQLite remains the supported production
  backend; there is no server picker or production migration in this release.
- Updated user guide and guided tour. Back up first and update every PC: the database gains
  optional company-icon and Part Builder edit-version columns. Older clients do not enforce
  the new stale-edit protection.

### Version 0.2.16

- **Assemblies.** Part Builder has a new **Sub Component** step: link a saved part and a
  quantity per assembly (nesting works), then choose how Quote Builder prices it in **Assembly
  pricing** (Component quantities, Assembly quantity or Commodity). Quote Builder shows the three
  prices side by side with the saved choice highlighted, plus **Assembly Cost Breakdown...**.
  Saving an order for an assembly in Job Builder now also makes a job for every manufactured
  component and lists purchased components to mark Received. Components have their own travelers
  (**Component PDF...**), QR scans, Shop Board cards and dates (five days before the parent unless
  you edit them). Components never add invoices, revenue or PO progress.
- **Master Schedule.** A **By Job / By PO** switch, whole-order rows that expand into lines and
  components (**Expand All** / **Collapse All**), closing several lines together, and column
  headings you can drag (**Reset Column Order** restores the default). Selected lines or a whole
  order can be shown in Crystal Ball, whose tables also have movable columns. Gather Documents
  keeps other POs' files separate.
- **Job Builder shelf stock.** PO Lines has a **Stock** column and Job Info a stock line showing
  whether Crystal Ball's shelf count covers the line, covers part of it, or no count exists
  (counts over 30 days old are marked). **Update Stock...** sets the count without leaving Job
  Builder, if you have Crystal Ball access. Stock is shown only; it is not reserved or taken off
  the job.
- **Quality Builder.** Visual Accept/Reject checks and two-gauge H/I measurements, with separate
  indicator assignment, calibration evidence, reports and packet gathering.
- **Licence.** Open ERP is now licensed under AGPL-3.0-or-later. Every release carries the
  matching source zip (`OpenERP-<version>-source.zip`).
- The user guide and the 45-page guided tour describe all of this.
- **Back up first and update every PC before using these.** The job database gains component-job
  columns and a purchased-component table (an addition; nothing is removed or rewritten), and the
  two new Quality Builder checks add workbook columns. A PC still on 0.2.15 does not understand
  component jobs and can discard the new workbook columns.

### Version 0.2.15

- Fixes the 0.2.14 error **"Something went wrong: 'popdown'"**. Once Quality Builder had been
  opened, opening any drop-down list elsewhere (for example choosing your name in Time Tracker)
  showed that error, often several times in a row. Quality Builder's keyboard and foot-pedal
  shortcuts (Ctrl+M, Ctrl+R, Ctrl+N) now respond only while you work inside Quality Builder and
  no longer run in other modules. The shortcuts themselves work as in 0.2.14.
- No database or workbook format change from 0.2.14.

### Version 0.2.14

- **Ctrl+S saves** in the editor or settings dialog you are using. It presses that screen's
  normal Save button, with the same checks and prompts; it never runs Save All, an export or a
  measurement submission.
- Quality Builder foot-pedal shortcuts: **Ctrl+R** remeasures the current reading (also from
  its failure dialog) and **Ctrl+N** moves to the next part only after the current part is
  Complete. Ctrl+M still captures from a measurement module. Suggested three-pedal layout:
  Ctrl+R, Ctrl+M, Ctrl+N. Do not bind pedals to Space or Enter. The user guide has a new
  **Keyboard Shortcuts and Foot Pedals** section and the guided tour a matching page.
- Closing is faster: once any unsaved-work questions are answered the window disappears while
  the recovery backup finishes. Finance and Master Schedule open and return faster.
- Measurement modules: **Open Setup...** now passes Open ERP's light or dark colours to the
  module, so a module that supports it (U-WAVE 0.2.1 and later) shows its setup window in the
  same look. Close and reopen setup after changing the theme. Older modules work as before.
  Installed U-WAVE modules are offered 0.2.1 by **Help > Check for Updates...**.
- No database or workbook format change from 0.2.13.

### Version 0.2.13

- New **To Do** summary. When Open ERP starts, a window lists what may need attention soon:
  purchase orders due within 14 days, unpaid invoices whose payment is due within 5 days and
  quote follow-up reminders due within 5 days. Anything already overdue is included, first in
  each section and in red. Dollar amounts are not shown. It is not modal: drag it aside or
  click the main window and keep working, and bring it back (refreshed) from the **To Do**
  button at the right end of the top bar. Select an item and click **Open...** (or
  double-click) to see it in its builder. **Print...** makes a one-page PDF. Tick **Don't show
  again today** to skip the startup pop-up for the rest of the day on that computer; the To Do
  button still works. When nothing needs attention a friendly message is shown instead.
- People who are signed in without administrator access see only their own quotes in the To
  Do list, and the Shop Floor view sees only the purchase-order section.
- Administrators can change the three day counts and the all-clear messages under
  **Database > To Do Settings...**. They are shared by every PC.
- Fixed: in Quote Builder, choosing a part (from the Part # suggestions or **Load Part
  Build...**) no longer wipes the header you had already typed (customer, quote number,
  date requested, requested by, lead time). Testers who worked around this by picking the part
  first no longer need to.
- No database change: the To Do settings use the existing shared settings table. The user
  guide and guided tour describe the To Do window.

### Version 0.2.12

- The Inspection module is now called **Quality Builder** in the sidebar, window title,
  traveler/report captions, user guide and tour, to match the other Builder modules. Only
  the name changed: the tabs (Inspection Plan, In Process, Inspection, Results), saved jobs
  and workbooks are the same.
- Open ERP can now update installed measurement modules. The daily update check and
  **Help > Check for Updates...** also look at the GitHub repository a module names in its
  `module.toml` (`update_repository`) and, if a newer release exists, ask whether to
  download it. Nothing installs without a Yes; a failed check or download never touches the
  installed module. The module's settings and links are kept. Modules installed before they
  declare `update_repository` (U-WAVE 0.1.0) must be replaced by hand once; U-WAVE 0.1.1 is
  the first that updates itself. See "Measurement module updates" below.
- No database or workbook format change from 0.2.11.

### Version 0.2.11

- Measurement devices can now be added as independent helper programs. Settings >
  Measurement Devices... is always available and lets you add a module zip, open its
  setup, restart it, view its log or remove it. Only install modules from publishers you
  trust; packages are not signed yet.
- Modules and Open ERP update separately. Programs are installed per Windows user under
  `%LOCALAPPDATA%\Open ERP\modules`; their settings and links are kept in `module-data`
  when a module is updated or removed. Each asset must be linked in only one module.
- Capture (Ctrl+M) is available when a module is installed. It keeps the five-second
  timeout, reported-unit checks and same-instrument A/B validation. Ordinary keyboard
  gauge input remains available.
- The separate experimental Mitutoyo U-WAVE 0.1.0 module reuses the visual transmitter
  linking window and includes Simulator (demo). Simulator checks are not hardware
  certification: actual receiver/transmitter and VCP driver testing is still required.
  The ERP installer does not bundle U-WAVE code or manufacturer drivers.
- No database or workbook format change from 0.2.10. Back up the database, external
  documents and per-PC module settings before updating.
- Finance > Reconciliation is simpler. Choose a year and month with the shared Report Year
  and month controls; the board shows that calendar month. A single **Bank Files...** helper
  has three drop boxes (In-progress CSV, Complete CSV, Statement PDF). PNC's own CSV
  download is accepted as-is and checked against the statement PDF; a mismatch lists the
  dates and amounts that differ. In-progress CSVs are saved as `YYYYMMDD filename` so they
  stay in upload order. **Edit Account...** renames an account. New Statement and Edit
  Statement are gone; Mark Reviewed is always available and explains the next step.
- The board keeps earlier unmatched expenses and paid invoices until they are matched, so
  a payment that posts in a later month can still be linked. **Owner Paid...** records an
  expense paid from the owner's funds (new Expense Entry field **Paid from**) or an invoice
  paid into the owner's personal account (new payment method **Owner personal account**);
  neither needs a bank match, and Reconciled Cash counts them on their own date.
  Invoices paid together with one payment document are suggested together for the deposit
  they add up to.
- Database change: expenses gain a `paid_from` column (added automatically; existing
  expenses are Business funds). Back up the database before updating, and don't open the
  same database with 0.2.10 after saving owner-paid expenses.

### Version 0.2.10

- Inspection plans can show a picture for each characteristic. Image > Set Image... on
  Inspection Plan chooses a stock image or uploads/selects a custom image in the part's
  INSPECTION PLAN folder; Inspection and In Process show it in Current Characteristic.
  Settings > Stock Inspection Images... manages the shared starter library under
  `800 TEMPLATES\INSPECTION IMAGES` in the document folder. Image files are never deleted
  by clearing a link; back them up with the plans and jobs.
- Inspection Plan's buttons are grouped into Drawing..., Balloons... and Image... menus.
- Starting a loaded job on Inspection or In Process first opens Assign Equipment, listing
  every characteristic so assets can be assigned to one or several rows before measuring.
  Assign Equipment... reopens it; In Process assignments stay temporary.
- One User Guide: the separate Inspection Help guide is merged into the suite guide, which
  standalone Inspection opens at its Inspection section.
- Optional measurement-accessory hooks (Capture / Ctrl+M with a five-second limit, Gauge
  button keyboard entry, Settings > Measurement Devices...) appear only when an accessory is
  registered. No accessory ships with this version, so gauges work as before.
- No database change. Workbook change: plans and jobs gain an optional Image column. Open ERP
  0.2.9 and earlier drop image links when they save a workbook, so upgrade every PC that
  edits inspection plans or jobs. Fresh example inspections show caliper pictures; existing
  examples are not replaced automatically.

### Version 0.2.9

- Inspection records now link measuring tools by their stable Metrology ID while retaining
  the tag used on each historical measurement. Old tags can be retained as aliases during
  a separately reviewed migration; changing a prefix or type code does not automatically
  change existing tags.
- Master Schedule's search matches all linked invoice numbers, including earlier partial
  invoices. Existing customer, status, billing and Show closed filters still apply.
- Fresh example databases demonstrate current Metrology tag formats, No Quote reasons and
  additional quote follow-up outcomes. Existing examples are not replaced automatically.
- Database change: `metrology_tag_aliases` and tag uniqueness safeguards are added.
  Back up the database and external documents, close Open ERP on every PC and upgrade all
  PCs before retagging tools or editing ID-aware inspection workbooks.

### Version 0.2.8

- Quote follow-up reminders. Generating a quote's PDF for the first time marks it sent and sets
  the next reminder 14 days later. Quote Builder has a Follow-up... button (saved quotes) that
  opens a small window: Status pull-down (Open, Won, Lost, No response), a Next reminder date
  picker, Close Quote..., the Sent date and a notepad. The notepad is a plain text file,
  `QUOTE <number> - notes.txt`, kept in the customer's QUOTES folder beside the PDF.
- Master Schedule has a new Quotes tab listing quotes that need follow-up (late in red, due
  within 3 days in amber). The tab title shows how many are due. A signed-in person who is not
  an administrator sees only their own quotes. Quotes sent before this version have no sent
  date and appear only after you set one in the Follow-up window.
- Quote PDF: the No Quote reasons now start on their own page, and every page has a small
  "Q-1234 pg 2/3" label at the top right so a printed packet can be put back together.
- Finance's planning scenario asks the same Save? question as the other screens, as do Expense
  Tracker, Material Certificates, Material Planner, Employee Registry and the Tooling tabs.
- Fixed: an Invoice or inspection report PDF failed when a name or note contained a < or & sign.
- Fixed: Job Builder no longer opens a fully closed PO when it starts.
- Database changes: one new table for quote follow-ups, added automatically on first start.
  Back up the database and documents first and update every PC; a database upgraded by 0.2.8
  should not be used with an older version. Notes files are in the documents folder, not in
  database backups. The example database is not upgraded automatically (use Example
  Database... to see the new sample quotes).

### Version 0.2.7

- Quote Builder: enter 0.00 in Override Price... to mark a line No Quote and give the reason.
  The PDF prints "No Quote - see reason (n)" on that line and adds a second table under the
  quote listing each such part and its reason, the same width as the quote table. No Quote
  lines are never used as a price by Invoice Builder, PO Builder, Quote History, the Master
  Schedule or Crystal Ball.
- Part Builder, Quote Builder, PO Builder, Invoice Builder and Contact Registry now ask the
  same question before New or Open replaces unsaved work: Save first? Yes saves then
  continues, No discards, Cancel goes back. Part Builder's New and Master Schedule's Open in
  Part Builder ask only when something is unsaved.
- The record chooser windows (Open Quote/PO/Invoice/Part Build, Select PO and similar) have a
  Customer drop-down beside Search.
- Contact Registry: the Documents... button sits in an Agreements and Documents box that says
  how many documents are in the company's folder, for NDAs and other agreements.
- Master Schedule: the Open actions follow the pipeline order (Part, PO, Job, Invoice Builder)
  and are all named "Open in ...". Open Invoice is now Review Invoice....
- Finance: repeated identical charges in a PNC paired import are imported with a warning
  instead of being refused; the example database has a checking account showing every bank
  entry state.
- Database changes: one new column on quote lines, added automatically on first start. Back
  up the database and documents first and update every PC; a database upgraded by 0.2.7
  should not be used with an older version.

### Version 0.2.6

- Shared settings now live in the database instead of per-PC files, so every PC agrees:
  Metrology categories/manufacturers, CPI inflation data, the Metrology asset tag format
  and the machine list. Supplier choices in Expense Tracker and Finance come from Contact
  Registry (inactive contacts are no longer suggested anywhere).
- Asset tags are now PREFIX-TYPE-NUMBER, for example TJD-CAL-0007. Administrators set the
  prefix and each category's type code in Metrology Settings. One number counter is shared
  by every prefix and type. Existing tags never change.
- Update CPI Data is administrator-only; one check per quarter covers every PC.
- Inspection's Inspector is a pull-down of active employees, defaulting to whoever signed
  in (people without administrator access can choose only themselves).
- Scheduling and Tooling share one machine list. Tooling machine names that do not match an
  existing machine appear in Machine Capacity as unclassified with zero capacity until set up.
- Database changes: new shared tables and a Tooling machine link, upgraded automatically on
  first start. A database upgraded by 0.2.6 cannot be used with an older version. Back up
  the database and documents first, and update every PC.

### Version 0.2.5

- Generated documents now follow one pattern. Generate Quote, Generate Invoice, packing
  labels, Traveler PDFs and packets, material plan cut sheets, tool build sheets,
  material labels and inspection reports save the record copy in the matching ERP folder
  and a convenience copy in Downloads. The confirmation describes the ERP location
  generally, and its Downloads path opens the folder in File Explorer. Stock labels and
  blanket travelers remain Downloads-only.
- Quote Builder's Generate Quote saves into the customer's ERP quotes folder instead of
  asking where to save, plus a copy in Downloads > Open ERP - Quotes.
- Finance bank import: repeated identical charges on one day are imported separately
  with a warning to check them against the statement, and a standard CSV that overlaps a
  paired PNC import no longer duplicates transactions. Paid invoices drop off the
  reconciliation board sooner.
- Finance has an example checking account that shows every bank entry state.
- Master Schedule's Open actions follow the pipeline order, and Open Invoice is now named
  Review Invoice. The quick Create Invoice... popup is removed: bill a line with Open in
  Invoice Builder..., which handles price, date, terms and the invoice PDF in one place.
- No database changes since 0.2.4.

### Version 0.2.4

- Finance Reconciliation has a four-column visual matching board with manually confirmed
  links and amount-only suggestions. Expense cards are limited to the statement period;
  existing outside-period matches remain intact.
- Bank Files combines CSV/PDF import and attachment of verified originals. Copies are
  stored in the document folder. An offline interactive report links supporting evidence
  and includes a printable PDF packet.
- Inspection and document-gathering improvements from the latest source changes are included.
- Back up both the database and external documents, close Open ERP on every PC and update
  all PCs. Database backups do not contain the stored bank files or other documents.

### Version 0.2.3

- Crystal Ball: right-click a part and choose Print Stock Label... for a 62 x 25 mm shelf
  label (part number and revision, the year's 3-year average, and a barcode of the part
  number). Saved to Downloads > Open ERP - Stock Labels only; nothing is kept in Open ERP.
- Blanket releases: packing labels no longer print the release reference twice
  (78051-R04-R04) when it was typed into the PO number, and PO Builder now asks before
  saving a release whose Customer PO # already ends in a reference like -R04.
- Invoice Builder: switching an invoice to a different PO asks first; lines closed on the
  Master Schedule cannot be added; the packing slip's Qty Ordered shows the PO quantity.
- Job Builder's PO lists leave out POs whose lines are all closed, like Invoice Builder.
- Part Builder's Open... asks before discarding unsaved changes.
- Quantity boxes in Quote, PO and Invoice Builder refuse decimals (2.5) instead of quietly
  cutting them to whole numbers.
- Help: the user guide now covers every module in full, and the guided tour describes every
  button, with new pages for blanket releases and Finance's Tax Preparation and
  Reconciliation tabs.
- No database changes since 0.2.2.

### Version 0.2.2

- Database > Backup Settings... (administrators): turn automatic backups on or off and choose
  how long to keep them - every backup for 48 hours, then one per day for 14 days, one per
  week for 8 weeks, and one per month after that (all editable). Older automatic backups are
  pruned after each new backup; manually named backups are always kept.
  **The first backup after updating prunes existing old snapshots under these defaults.**
  Change the settings first if you want to keep more.
- Optional 3-2-1 copies: a second copy on a different drive and an offsite copy on a network
  share or cloud-synced folder. An unreachable copy is skipped and retried; the local backup
  is never interrupted. Settings are stored in the database and apply to every PC.
- Startup no longer fails if a settings file was saved with a UTF-8 byte-order mark by
  another program.
- Internal groundwork for future PostgreSQL multi-user support; no visible change.
- No schema changes since 0.2.1. A PC still on 0.2.1 keeps creating backups but does not prune.

### Version 0.2.1

- The inspection drawing window has a standard maximize button, so it can fill a
  second monitor without dragging the edges.
- The Back-button easter egg now needs 99 presses in a row, so testers will not
  trigger it by accident.
- The Inspection user guide explains that an "Inspection Audio" warning means the
  computer could not play the chime and that turning Chime off is safe.
- No database changes since 0.2.0; update every PC at your convenience.

### Version 0.2.0

- Optional employee-number sign-in per database (Database > Users & Permissions...):
  roles (Admin, Office, Shop Floor seeded at the time) plus per-employee Allow/Deny decide which
  modules are built. Shop Floor sees Master Schedule Calendar and Board only. Time
  Tracker is limited to the signed-in employee unless they have Users & Permissions.
  Off by default; a convenience guard, not security.
- Machine-level scheduling: assign Kanban operations to individual machines when a
  work center has two or more; per-machine load bars on the Board and shop display.
- Back/Forward module navigation (buttons and Alt+Left/Right), User Guide search,
  renamed Customer Drawing / Inspection Drawing buttons, the inspection drawing window
  stays in front and remembers its position, and inspection chimes work on Python 3.13.
- Back up the database and external documents, close all clients and update every PC.
  New tables (machine assignments, permissions) require this version for new recovery
  exports. Existing cloud-sync/single-writer restrictions remain. No business data is bundled.

### Version 0.1.20

- Expense Tracker adds supplier credits/refunds, optional same-supplier purchase links
  and noncash applications. Reconciliation and signed expense/tax reporting support credits.
- Complete Kanban routes can move without separate review; the first move freezes their
  estimates. Manage Operation Rates adds configurable default routing minutes and a
  single-window Add/Edit form. Cards use integrated part/revision headers colored for
  the next work center, with invoice status shown only for finished cards in Complete.
- Existing Part Builds with legacy duplicate identities can save routing edits in place;
  creating new duplicates is still blocked.
- Final Inspection filters asset tags by the plan's metrology category and revalidates
  on recording. In Process behavior is unchanged.
- Inactive Contact Registry companies sort last and appear gray. Blankets has a bottom
  horizontal scrollbar. Quote History is now below the Part Build cost summary.
- Back up the database and external documents, close all clients and update every PC.
  Additive credit/routing fields require this version for new recovery exports.
  Existing cloud-sync/single-writer restrictions remain. No business data is bundled.

### Version 0.1.19

- Finance adds a Reconciliation workspace with named accounts, statement balances,
  checking CSV import, pending exclusions, partial/grouped invoice and expense
  matches, classifications, evidence, review warnings and CSV review exports.
  Creating an expense or marking an invoice paid requires an explicit action;
  ordinary matching does not change source transactions. Reviewed periods remain
  editable, with warnings when matched source data changes.
- P&L adds Reconciled Cash timing: confirmed bank-posted receipts and payments,
  plus classified Other Income. Missing, stale, pending and off-bank amounts are
  excluded with provisional coverage warnings, never replaced with projections.
  Owner contributions, transfers and loans are not income.
- Finance includes a Tax Preparation review/export worksheet and an editable
  federal/state tax-burden estimate following the selected P&L basis. These are
  provisional planning tools, not filing advice or verified tax liabilities.
  Detailed estimates use displayed 2025 rules; local taxes require confirmed inputs.
- Invoice Due calendar adds paid/closed dark green, paid bright green, overdue
  bright red and due-today-through-five-days orange. Closed paid entries appear
  automatically; mixed groups retain unpaid urgency. PO Due colors are unchanged.
- Material certificates can share one source PDF across separate material lines.
- Back up the database and documents and close Open ERP on every PC before
  upgrading. Reconciliation tables are included in database recovery snapshots.
  Use the new version on every PC before restoring new snapshots. No shop-specific
  bank records, documents or settings are included. Single-writer/cloud-sync
  restrictions still apply; supplier-credit entry remains deferred.

### Version 0.1.18

- Main-suite Create/Update Traveler prepares an inspection job from its saved plan.
  Missing plans show setup guidance. Existing jobs receive only PO/quantity header
  updates; recorded plans, measurements and QC details are preserved.
- Inspection workbooks and new traveler folders use part + PO/release names instead
  of quantity/due date. Internal PO-line links distinguish duplicate lines. Scanning a
  traveler opens its existing inspection. Ambiguous matches, reduced quantities below
  recorded part counts and pending inspection edits require review.
- Startup database selection shows background read-only health checks and offers
  Recover Database before opening a damaged database. Recovery writes to a new file
  from either an intact SQLite backup or JSON exports; it never replaces the source.
- JSON recovery preserves suite identity/metadata, historical-import audit records
  and the supported legacy material-plan customer column. Older snapshots still work.
- Back up both the database and documents and close Open ERP on every PC before
  upgrading. Use the same version on every PC; older builds can create quantity-named
  inspection copies. Existing external workbooks/folders are not bulk-renamed by Setup.
  The authorized live-data rename was performed separately with verified local backups.
- Database snapshots do not back up inspection workbooks or other external documents.
  Existing single-writer/cloud-sync restrictions still apply.

### Version 0.1.17

- Packing-label regeneration preserves Windows `desktop.ini` metadata instead of
  rejecting existing label folders, including Downloads convenience copies. Other
  unrelated files remain protected. The 0.1.17 installer was rebuilt in place before
  tester distribution at the user's request.
- Sales adds customer folders beside the selected database and a customer-prefilled Word
  contact-notes template. Open Customer Folder lets users choose dated/project documents;
  Save As Copy creates an unused filename. Shared editing stays in external document tools.
  Sales files need their own backup; database recovery snapshots do not include them.
- Fixes Master Schedule failing to load with `no such column: po.customer_id`, while
  preserving linked-customer payment terms and the legacy name fallback.
- Expanded records-only example covers routing, service minimums, plate yield, quote tiers,
  blanket releases, board progress, machine capacity, invoices, attendance and finance.
  Includes an approved reference snapshot of collets, drills and reamers, not a live price feed.
  Existing examples stay unchanged unless the user explicitly resets them.
- Refreshed Guided Tour: 36 screenshot pages plus the tester checklist, including Sales,
  quote output and Finance budgets. Startup self-test now fails on handled error dialogs
  and checks creation of a customer Word document.
- Back up the shared database and documents, save work and close Open ERP before upgrading.
  Existing single-writer/cloud-sync restrictions still apply.

### Version 0.1.16

- Help > Guided Tour: a clickable tour of every module (33 pages) built from screenshots of an
  example company. Hover a highlighted control to see what it does and what it connects to.
  The tour includes a tester checklist with notes.
- Inspection and In Process: Show Drawing opens a pop-out drawing that boxes the current
  balloon's dimension and follows along as you measure. Inspection Plan > Set Location... sets
  or fixes a balloon's box.
- Inspection Plan drop-downs (Type, Units, Inspection Method) open on the first click.
- PO Builder > Delete PO... removes a mistaken, unused PO with its jobs and travelers. It refuses
  invoiced POs and blankets that have releases, and keeps the files.
- Time Tracker: a Set Current Time button for each of Start and End.
- Dark is now the default theme; a saved View > Dark Mode choice still wins.

### Version 0.1.15

- Customers are now linked by ID on parts, quotes, POs, jobs, travelers, invoices, material
  plans and Crystal Ball. Renames carry through, and issued paperwork keeps its printed name.
  Contact Registry adds an Inactive flag and refuses to delete customers that records still use.
- Master Schedule can print a temporary blanket traveler (blanket total, remaining, stock and
  parts to make) to Downloads. The closed-lines message has "Don't show again this session".
  After a convenience document is saved, Explorer opens its folder.
- Data safety: In Process stock checks never write the job workbook. A PO line that a job or
  invoice uses can't be removed. Changing a paid invoice asks first and keeps its payment.
  Bill-to addresses follow the customer link. Combine Revisions leaves paid lines alone.
  Fusion import matches tools by vendor + part number.
- Two PCs editing at once: saving a customer that someone else changed asks before overwriting.
  Invoices can't over-bill a PO line. Mark/Clear Paid refuses if the payment changed meanwhile.
  Finance reads all its data in one consistent snapshot.
- Faster: modules open quicker. Schema setup runs once and only writes when needed. Master
  Schedule doesn't reload on every tab switch, search fields don't re-query on every keystroke,
  and Crystal Ball waits for typing to pause. Inspection saves the workbook in the background,
  so each entry is ~20 ms instead of ~1.5 s on large jobs.
- A missing or offline shared database is reported instead of being silently replaced by an
  empty one.
- Update every PC: 0.1.14 cannot restore recovery snapshots taken with 0.1.15. Back up the
  shared database and documents, then save work and close Open ERP on every PC before upgrading.

### Version 0.1.14

- Master Schedule production follows the shop board: New, In Process, Complete and
  Delivered. Billing/payment has its own column; invoices and payments no longer advance
  production. New jobs remain New until their cards leave the New column.
- Delivered requires a reviewed, unchanged, finished route and saved invoices linked to
  the exact PO line covering its full ordered quantity. Multiple invoices can cover a lot.
  Invoice coverage is checked again when moving the card. A saved invoice is sufficient;
  generating its PDF and receiving payment are not delivery prerequisites.
- Cards show invoice coverage and delivery eligibility in normal and shop-floor views,
  with a green delivery-ready indication. Actions now say Create Invoice / Record Payment.
  Close Line is offered for Delivered production with Paid billing.
- Existing Not Started/Shipped board locations migrate to New/Delivered without resetting
  operations or history. Historical manual production notes remain stored but no longer
  override board progress. Conflicting custom New/Delivered columns report an upgrade error.
- Shared document, board, window and editor helpers have been separated to reduce circular
  dependencies. Regression tests run faster using disposable test databases only;
  production database durability settings are unchanged.
- Optional P-touch label layouts and 3D-printable trade size 3 tag models are available from
  [Open-ERP-Label-and-Tag-Support-Files.zip](https://github.com/tjd10684-bit/Open-ERP-Downloads/blob/main/support-files/Open-ERP-Label-and-Tag-Support-Files.zip).
  They are not required to install or use Open ERP.
- Back up the shared database and documents, save work and close Open ERP on every PC before
  upgrading. Update all PCs before resuming shared work. This installer contains no business
  data or historical imports; existing single-writer/cloud-sync restrictions still apply.

### Version 0.1.13

- Master Schedule adds a shop Kanban board, reviewed operation routes, repeat work-center
  visits, a shop-floor display and configurable machine hours with weekly backlog indicators.
  These are planning estimates, not automatic scheduling or individual-machine assignments.
- PO Builder adds optional unit prices, exact-quantity quote suggestions and saved-line
  price editing. Planning and new invoice lines use saved PO prices where appropriate;
  existing invoices are not repriced.
- Finance order/payment timing includes unreleased blanket remainders at their blanket
  due dates, subtracting linked releases without double-counting. Actual revenue and the
  production-schedule forecast remain separate.
- Inspection Generate Report saves both Full (lot summary, part details, asset list and
  recorded calibration certificate PDFs) and Summary (lot summary only). Gather Documents
  offers both reports and the separate evidence files; users choose their packet contents.
- In Process supports temporary unsaved stock checks from the selected inspection plan.
- Crystal Ball Rankings shows dotted current-year pace, with current-year dollars clearly
  identified as nominal rather than CPI-adjusted.
- Refresh/filter database work is reduced, and native combobox popup focus is improved.
- Optional P-touch label layouts and 3D-printable tag models are available from the public
  support-files zip linked under Updates below; they are not needed to use the application.
- Back up the shared database and documents, save work and close Open ERP on every PC before
  upgrading. Update all PCs before resuming shared work. This installer contains no business
  data or historical imports; the existing single-writer/cloud-sync restrictions still apply.

### Version 0.1.12

- **Update now** downloads the installer with progress and Cancel, verifies its size and
  SHA-256 checksum, runs the normal unsaved-work close checks and starts Setup. Users on
  0.1.11 or earlier must install this release through the existing download-page flow once.
- Material Certificates adds a separate **Material Tag Line** for two fixed 12 pt lines,
  without changing Material / Spec. Labels use a fixed 62 x 88 mm layout with a large
  level-H QR code; enter a fitting tag line before printing.
- Master Schedule calendar groups expose **Open Invoice...** directly, opening one invoice
  or offering a chooser for several. Projected-only entries do not open invoices.
- Inspection material scans show **Tag accepted** clearly; clicking Use Tag after a scanner
  submits with Enter no longer produces an empty-scan error.
- Installer contains application code and assets only, with no business data or imports.
  Back up the shared database and documents before upgrading.

### Version 0.1.11

- Quote History adds read-only quantity-based price charts with optional shared CPI
  adjustment. Current-year prices remain visible as dotted unadjusted points when annual
  CPI is unavailable. Quote PDFs retain line totals but no misleading grand total.
- Quote Builder and Crystal Ball share manual **Update CPI Data...** and automatic
  three-calendar-month checks against public BLS annual CPI data, with offline cache.
- Employee Registry adds employment/personal/emergency details, optional hourly/annual
  pay and employee documents. **Quote PDFs now use only work cell/email**; existing
  personal contacts are not copied. Enter work contacts to print those lines.
- Time Tracker adds multiple manual work sessions per employee/day, Clock-style time
  controls, Sunday-first calendar totals, overnight splitting and overlap prevention.
- Master Schedule adds a compact grouped-PO calendar, hover details, existing right-click
  actions, highlighted today and **PO Due / Invoice Due** modes. Uninvoiced balances
  project due dates using customer Default Terms, then NET30; estimates are labeled.
  Actual unpaid invoices due within five days have green text, with red warnings first.
- Expanded profiles/time entries/folder links participate in recovery and timeout drafts.
  There are no restricted HR permissions or payroll calculations. Back up the database
  and actual document files before upgrading; employee pay/contracts share existing access.
- Installer includes no business data or historical workbook imports. Source self-tests
  and frozen verification cover all 17 modules.

### Version 0.1.10

- Quote PDFs add employee-based salesperson contacts, letter-style customer addresses,
  combined part/revision labels, editable lead times and customizable random closing messages.
  The PDF action is now **Generate Quote**.
- Employee Registry stores reusable names, cell numbers, emails and active status.
- Company Profile adds logo/color previews and customizable report colors; packing labels
  support color or monochrome output, PNG export and document gathering.
- Inspection batch asset lists include measuring asset tags and calibration certificate
  references, grouped with calibration certificates when gathering documents.
- Customer PO attachments can be staged before saving a new order, with draft/retry support.
- Contextual right-click help opens a read-only, copyable user guide. Invoice generation
  wording and Expense Tracker toolbar order are clearer and more consistent.
- Includes all 0.1.9 charts and update notifications below. Employee profiles do not yet
  provide time-clock, payroll or user-access controls.

### Version 0.1.9

- Rankings adds selected-part annual history and three-year projections, total sales and
  weighted average price metrics, optional U.S. CPI-U adjustment, hover values and a
  window-bounded resizable chart with dynamic Y-axis scaling.
- Background startup update notifications check the public downloads repository at most
  once per 24 hours. **Help > Check for Updates...** checks immediately; no automatic installs.
- Includes all 0.1.8 forecasting and historical reporting improvements listed below.

### Version 0.1.8

- Crystal Ball adds monthly demand, customer and part outlooks, customer comparisons,
  and multi-year annual trends with selectable fit years, exclusions and indexed growth.
- Historical order prices appear separately in Finance; they do not create invoices,
  payments or accounting revenue. Crystal Ball assigns order demand by due date.
- Projections include a fixed filtered totals row. Recovery exports retain historical
  order pricing and provenance.
- Includes the previously synced document gathering, automatic inspection-plan saving,
  duplicate guards, permanent blanket-release numbers and Bluetooth chime improvements.

The installer includes application code and assets only, not the live database,
historical workbooks or customer documents. Historical data transferred into the shared
database is already there; running Setup does not import it again.

Copy `OpenERP-Setup-<version>.exe` to the shared drive (or a USB stick) and have them run it.

- Windows SmartScreen will warn about an "unknown publisher", because the installer is not
  code-signed. Click **More info** then **Run anyway**.
- It installs into `%LOCALAPPDATA%\Programs\Open ERP` for that Windows user only.
- On first start, Open ERP creates a made-up **example database**
  (`Documents\Open ERP Example\Example.sqlite3`) and selects it, so testers can try every screen
  without real data. **Example Database...** in the database window reopens it or resets it to
  a fresh copy.
- For real work, choose **Browse...** and pick the shared
  database on the `G:` drive (the same file everyone uses). Do not create a new one unless you
  mean to start a separate set of records.
- The document folder is found automatically when the shared drive is connected. If not, use
  **Database > Document Folder... > Locate...**.
- Only one copy of the database should be written at a time from a synced folder; see the root
  README's shared database notes.
- Open ERP closes itself after 60 idle minutes (changeable under **Database > Session
  Timeout...**). Unsaved work is saved first, or kept as a draft to reopen from
  **Database > Unsaved Drafts...**. Restart Open ERP after a timeout before starting new work.

## Updates

Public installer distribution uses
[Open-ERP-Downloads](https://github.com/tjd10684-bit/Open-ERP-Downloads).
Testers do not need a GitHub account. The source is developed in the public
[Open-ERP-DEV](https://github.com/tjd10684-bit/Open-ERP-DEV) repository.
Open ERP is licensed AGPL-3.0-or-later, so **every release also carries the exact source of that
installer** (see "Publishing the source" below). Apart from that source zip, only verified
installers, checksums, contract labels and release notes belong in Open-ERP-Downloads; never upload business
databases, customer documents, settings or private notes. The first
public installer, **0.1.9**, was published on 2026-10-15.
Testers can bookmark [Windows releases](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases).
**Do not mark Windows-only releases Latest.** The installed Linux 0.5.3 helper reads
`/releases/latest`. Keep that flag on 0.5.3 until the server updater has its own release
selection. Publish Windows as stable (neither draft nor prerelease), with `--latest=false`.
Each Windows release contains Setup, SHA256SUMS.txt, a contract label, the source zip and release notes. Anonymous
download and checksum were verified for 0.1.9.

### Publishing the source (AGPL-3.0)

Open ERP is licensed AGPL-3.0-or-later, and the installer bundles PyMuPDF (also AGPL). Whoever
receives an installer is entitled to the matching source, so each release publishes it:

1. Tag the commit you released, in the development repository, and push the tag:

   ```powershell
   git tag -a v<version> <commit> -m "Open ERP <version>"
   git push origin v<version>
   ```

2. Build from a clean checkout of that commit. `packaging\build.ps1` uses the same Git
   commit for the source zip and the Windows label `OpenERP-contract-<n>.txt`:

   ```text
   Open ERP <version> uses server contract <n>.
   Source commit: <40 lowercase hexadecimal characters>
   Component: Windows
   ```

   Attach the generated file unchanged. Desktops read the contract from its name. The
   [0.5.3 Linux updater](../docs/linux-server-install.md#optional-server-updates) accepts only
   two-line pins for the development repository's `v<version>` tag. The third line prevents an
   accidental Windows **Latest** selection from authorizing a server install. To build a source zip by itself,
   run `packaging\make_source_zip.ps1 -Version <version> [-Commit v<version>]`.
3. Attach `OpenERP-<version>-source.zip` to the release together with Setup,
   `SHA256SUMS.txt` and the contract label `OpenERP-contract-<n>.txt`. The checksums file may
   list the source zip as well as Setup (one `<hash>  <file name>` line each, LF-terminated);
   the desktop updater only reads Setup's line. Desktops read the label's file
   name to find the release that matches the server; a release without one counts as
   contract 1, and one with two labels is skipped.

   ```powershell
   gh release create v<version> "installer\OpenERP-Setup-<version>.exe" "installer\OpenERP-<version>-source.zip" "installer\OpenERP-contract-<n>.txt" SHA256SUMS.txt `
     -R tjd10684-bit/Open-ERP-Downloads --title "Open ERP <version> for Windows" --notes-file <notes.md> --latest=false
   ```

4. Scan the zip for real customer names and other private details before uploading it,
   including the contents and file properties (author, saved folder) of spreadsheets and Word
   files. Open-ERP-DEV started from a cleaned snapshot and its history is public, so keep real
   business data out of every commit.
5. Verify the public release list offers the new installer to compatible Windows clients
   and the downloaded installer, label and source match the build. Independently check
   that `/releases/latest` still returns `v0.5.3` and the Linux helper reports no upgrade.

The zip is made by `git archive`, not copied from a working folder, so it can't pick up local files
(your `.venv`, databases, `.vscode`). Releases 0.2.0 to 0.2.15 got their source zips afterwards (made
with `-Slim` and `-StandIn` from their tagged commits, which predate Open-ERP-DEV); 0.2.16 was the
first release published with its source zip. The 0.1.x releases are no longer public.

Every release's notes must include this note about the optional support files:

> **Optional support files:** P-touch label layouts and 3D-printable trade size 3 tag
> models are available from
> [Open-ERP-Label-and-Tag-Support-Files.zip](https://github.com/tjd10684-bit/Open-ERP-Downloads/blob/main/support-files/Open-ERP-Label-and-Tag-Support-Files.zip).
> They are not required to install or use Open ERP.

The zip lives in the public repository's `support-files` folder, not in each release.
Update that zip when layouts or tag models change, and keep personal metadata out of it.

Qt starts an automatic desktop check on the workspace chooser, at most once every 24 hours
per local Windows user. **Check for Updates...** there or under **Help** checks immediately.
An unavailable workspace does not prevent checking. Automatic network failures are logged;
manual checks report failures. No GitHub credentials or business data are sent. This checks
published Windows releases even when running from source; Setup never pulls Git changes.

When a newer stable release is found and the user chooses **Update now**, Open ERP downloads
`SHA256SUMS.txt` and `OpenERP-Setup-<version>.exe` from that release into
`%TEMP%\Open ERP Updates` (older downloaded installers there are removed), with a progress
window and Cancel. The installer must come from the approved downloads repository's
`/releases/download/<tag>/` URL, match the published asset size, and match its SHA-256 entry;
otherwise it is deleted and the user may open the download page instead. Qt retries interrupted
transfers after 3, 10 and 20 seconds, never a checksum mismatch. It checks for unsaved work
before launching Setup (normal wizard, per-user, no admin). If Setup cannot start, the app
stays open and offers the download page. Otherwise Qt closes without repeating the prompts.
The next installed launch checks the running version against the requested release. Use
**Troubleshoot...** in the chooser or Help menu for a shareable report; update events go
to `open-erp.log`. Releases without a valid checksum file fall back to opening the download page.
**Every release must therefore include `SHA256SUMS.txt` listing its Setup.** Installs of
0.1.11 and earlier still open the download page; automatic installation starts with the
first update offered to a build that contains this feature.

Publish stable releases with a numeric `v<major>.<minor>.<patch>` tag (for example `v0.1.9`)
and attach the completed `OpenERP-Setup-<major>.<minor>.<patch>.exe` before publishing.
From Windows 0.6.0, local checks and installer diagnostics use the same list of up to 100
releases as the chooser. They exclude drafts and prereleases, compare numeric versions,
and require the matching uploaded Setup asset. Checksums and
release notes should accompany it. Existing 0.1.8 installers do not contain the checker;
users must install a new verified build once before subsequent update notifications work.

**Before sign-in**, Qt checks the release list against the selected private server's
`/v1/compatibility` response, using its saved certificate authority without credentials.
The automatic check skips unsaved addresses. With no confirmed server, it only offers
the running desktop's contract. If the user signs in during the check, Qt reuses the
release list and selects again for the actual workspace without repeating a prompt.

**Signed in to a server**, versions newer than 0.4.8 read the release list (up to 100
releases, skipping drafts and prereleases) and each release's contract label instead. They
offer only releases the server accepts; a newer release the server would refuse is held, and
a manual check says to ask the administrator to update the server. When the server refuses
the installed copy at sign-in, the chooser offers the release that matches it: the same
verified download and Setup, which can install an older version over a newer one (Setup
replaces the program files; settings, saved servers and drafts stay). The next launch confirms
that version. 0.4.8 and older don't refuse to open a local workspace a newer version
upgraded, so don't open local workspaces after going back to one of them.

### Measurement module updates

Qt checks installed measurement modules after opening a workspace, not on the chooser.
Their own `module-update-check.json` timestamp keeps the desktop's `update-check.json`
from suppressing that daily scan. **Help > Check for Updates...** checks both immediately.
A module opts in with one line in
its `module.toml`: `update_repository = "owner/name"` (a public GitHub repository; see the
SDK's `PROTOCOL.md`). For each installed module that has it, Open ERP reads that
repository's `/releases/latest`, which excludes prereleases and drafts, so **module updates
must be published as normal releases**. The release needs a numeric `v<major>.<minor>.<patch>`
tag, `<module id>-<version>.zip`, and a `SHA256SUMS.txt` listing it, all served from that
repository's `/releases/download/<tag>/`; the package is limited to 512 MB. An Open ERP
update is offered first, and the module prompt follows. Nothing installs without a Yes.

The download goes to `%TEMP%\Open ERP Updates\modules` with a progress window and Cancel.
It is deleted unless its size and SHA-256 match and its `module.toml` has the same `id`,
`publisher` and `update_repository` as the installed module and the release's version.
It is then installed exactly like **Add Module...**: the module stops, its program folder is
replaced, its settings in `module-data` are kept, and it restarts. A module that was
installed before it had an `update_repository` line must be updated by hand once, with
**Add Module...**; later releases are then offered automatically.

Build a new version and have users run the new Setup. It closes Open ERP if it is running,
replaces the program files and keeps every setting. Settings live outside the program folder in
`%APPDATA%\Open ERP` (theme, recent databases, document folder location, error
logs). Older module settings in `config\` next to the exe are also left in place.
Uninstalling (Windows Settings > Apps, or Start menu > Uninstall Open ERP) removes the
program but never the database, documents or settings.

## Feedback and crash reports

Unexpected errors are written to `%APPDATA%\Open ERP\logs\open-erp.log` and shown
in an "Open ERP Error" dialog that names that file. Testers can open the folder from
**Help > Open Error Log Folder** and send `open-erp.log` with a note about what they were doing.
**Help > About Open ERP...** shows the version, the database in use and the log location.
