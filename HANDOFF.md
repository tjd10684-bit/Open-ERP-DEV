# Open ERP handoff

Last updated: 2027-01-01

Running notes for whoever picks up the work next, person or AI. **This repository is public:** keep
customer and supplier names, people, part numbers, machine paths, credentials and private business
notes out of this file, like everything else here.

## Where things are

- **Open-ERP-DEV** (this repository): source, tests, documentation and packaging scripts. It
  started on 2026-12-01 from a cleaned snapshot of Open ERP 0.2.16; earlier history is not public.
  Work here day to day on every machine (fresh clone; see the root README).
- **[Open-ERP-Downloads](https://github.com/tjd10684-bit/Open-ERP-Downloads):** installers,
  `SHA256SUMS.txt`, source zips and release notes. Windows reads the release list
  (`master_front_end/updates.py`). Keep **Latest** on 0.5.3 for the installed Linux helper.
- **[Open-ERP-Module-SDK](https://github.com/tjd10684-bit/Open-ERP-Module-SDK)** (MIT, v1.2.0) and
  **[U-wave-module](https://github.com/tjd10684-bit/U-wave-module)** (AGPL, latest release v0.2.1):
  measurement modules. Module updates must be normal releases, not pre-releases.
- Licence: AGPL-3.0-or-later ([LICENSE](./LICENSE)), copyright TD Manufacturing.

Read first: the root [README](./README.md) (setup, running, tests, database precautions),
[packaging/README.md](./packaging/README.md) (build, self-test, release and source zip),
[docs/adr](./docs/adr/) (decisions), [qms_common's README](./libs/qms_common/README.md) (shared
widgets) and [ENTITY_KEYS.md](./libs/qms_common/ENTITY_KEYS.md) (identifiers).

## Current state

- **Windows 0.6.2 (contract 2), Windows only.** Adds **Reset Workspace** to the Qt chooser after
  a workspace mismatch (keeps the server certificate) and **Forget Server** beside the address.
  Published with **`--latest=false`**; Linux stays on 0.5.3/0.6.1 with no restart, and the
  Android APK stays on the 0.6.1 release. Regression: 4,515 passed, none failed, two skipped.
- **Open ERP 0.6.1 (contract 2): Windows, Linux setup screens and the Android app.** Published
  on Open-ERP-Downloads with **`--latest=false`**, so **Latest** stays on 0.5.3 and installed
  servers' updater offers nothing; 0.6.0 PCs find 0.6.1 in the release list. New servers check
  out `v0.6.1` and use `sudo open-erp-setup`. Existing 0.5.3 servers keep running, or take a
  [manual update](./docs/linux-server-install.md#manual-server-update) for the setup screens.
  The Windows change is the QR code on **Server Access > Connection Code**. The release also
  carries `OpenERP-Android-0.1.0.apk` ([clients/mobile](./clients/mobile/README.md)), signed with
  the release key in `%USERPROFILE%\.open-erp\android` (`open-erp-release.jks` and
  `key.properties`). **Keep an offline backup of both**: without them testers must uninstall to
  update. A phone with a development build uninstalls it once first. Regression: 4,511 passed,
  none failed, the two optional backup checks skipped.
- **Android app follow-ups:** the phone has no **Parts Cut** prompt when finishing Saw or
  Inspection (Material at the Saw records cuts); "update Part Builder from recorded moves" is a
  future desktop feature; iOS is Flutter's untested template; updates are manual APK installs.
  Flutter tests are not in `tests/run_parallel.py`; run `flutter analyze` and `flutter test` in
  `clients/mobile` (71 passed for 0.6.1).
- **Windows 0.6.0 / Linux 0.5.3 (contract 2).** Windows-only tester release. Publish
  `v0.6.0` as stable with **`--latest=false`**, not a prerelease. Keep the Windows line
  on the generated contract label. On 0.5.3 check before sign-in or in a server workspace;
  the old local Help check still uses **Latest**. No Linux checkout or restart. Before a
  server-only release, migrate the Linux helper off the desktop version and combined assets
  ([roadmap section 8](./docs/workspace-and-access-roadmap.md#8-independent-releases-and-optional-server-components)).
- **Qt administration:** server owners manage accounts and roles in **Administration >
  Users & Permissions**. Setup administrators have **IT & Systems > Server Access** for
  sessions, history and connection codes, with restricted account controls for non-owners.
  Server Health and Updates & Troubleshooting are pages. The workspace chooser still
  checks for updates before sign-in. All six account tests passed on disposable PostgreSQL
  with the unchanged 0.5.3 API, including the Windows release header and role editing.
  Refreshed 21 Qt tour screens; 28 legacy pages and the checklist are unchanged.
- **0.6.0 regression:** 4,461 passed, none failed, two optional backup checks skipped.
  Four New Year failures also reproduced on v0.5.3. Only the test dates changed: the
  Finance report now runs after both purchases, and the quote notes, history and Crystal
  Ball examples run in their fixture year. No reporting rules or CPI data changed.
- **Administration and updates (0.5.3 tester build).** Qt Company Settings (live sample
  quote), Document Management, local Users & Permissions and Database & Backups are workspace
  pages. Folder Cleanup can rebuild one eligible orphan as a blank revision with its drawings;
  it cannot restore routing or override a recorded deletion. Local Qt automatic snapshots
  still run on idle timeout, **not** hourly or on normal exit. The chooser checks for Windows
  releases before sign-in (current desktop contract if the server is unreachable); module
  checks stay after sign-in. Windows Setup does not change Git or Linux.
- **Linux setup screens (released in 0.6.1 for new installs):** [server-setup](./packages/server-setup/README.md)
  is a Textual app for the SSH window: install steps and a live dashboard, in a bright look
  that is deliberately different from the Qt client. Steps 1-15 work (13 waits for a PC to sign
  in, 14 runs and checks a backup, 15 restarts the server and checks what came back), and the
  screens run in tmux so a dropped SSH connection can be rejoined with `sudo open-erp-setup`.
  It talks only to a `System`; tests and `--demo` use the practice `DemoSystem`. On 2027-01-01
  it ran look-only on the training server (checked out at development commit `fa92d3e`; return
  it to a release tag). That found step 7's query failing on the 0.4 account layout and steps
  reading the standard profile while the service used a staged `APPDATA` one: step 7 now reads
  either layout, and steps 5-8 and 10 explain a custom setup instead of offering changes. The
  server was then tidied to the standard names and folders, and step 15's restart worked there.
  A restart (steps 1 and 15) is scheduled 10 seconds ahead with `systemd-run`, and the screens
  close after 5 so the SSH window isn't left showing them. The `c` copy key, tmux rejoining and
  the firewall step are still untried over SSH, and so is a full install on a blank machine (a
  Hyper-V VM on the programming PC needs VT-x enabled in its BIOS). `packaging/linux/open-erp-setup.py` (standard library only)
  builds its own venv from `setup-requirements.txt`/`setup-constraints.txt`. Because
  `update-server.py` refuses changes under `packaging/linux`, the first server release with it
  needs a [manual update](./docs/linux-server-install.md#manual-server-update).
- **Private server pilot:** training was upgraded manually to 0.5.3 (contract 2). The paired
  backup, HTTPS, watcher, eight alert rules and the first installed PC's sign-in and
  server update check passed. [Older servers need a manual upgrade](./docs/linux-server-install.md#manual-server-update)
  for the 0.5.3 features. Contract 2 stays in place; `folder-cleanup-rebuild` and
  `server-updates` are additive capabilities. [Optional Server Updates](./docs/linux-server-install.md#optional-server-updates)
  needs a one-time helper installation. The contract label pins the development tag's commit.
  A queued request is not an installation result. Worker tests use real disposable Git tags
  but simulate systemd and HTTPS. Rehearse the whole flow on disposable Linux before shop use.

- **Server Health (0.5.0 tester build, 2026-12-31; extended in 0.5.1; [ADR 0031](./docs/adr/0031-replaceable-monitoring-provider.md)).**
  Setup administrators get **IT & Systems > Server Health...**: nine tiles from
  `GET /v1/monitoring/health` ([monitoring.py](./packages/erp-api/src/erp_api/monitoring.py)),
  firing alerts, and Connected Devices with sign-out. Load (CPU, memory, CPU temperature,
  uptime), network (traffic, errors) and alerts come from a replaceable
  provider (`OPEN_ERP_MONITORING`): Prometheus on `127.0.0.1` first
  ([install](./docs/linux-server-install.md#server-health-and-prometheus)); alerts show only in
  Open ERP. Sessions now record PC name, address, release and last contact (new nullable
  `erp_user_sessions` columns, no schema bump). The 0.5.1 desktop shows seven tiles in two rows
  with Alerts and Connected devices as drawers below (a blinking symbol while an alert fires);
  0.5.0 desktops show all nine as tiles. Prometheus has been on the training server since
  2026-12-31 (127.0.0.1 only; its AMD CPU reports `Tctl`).
  Deferred: trends and a GPU/local AI tile (the empty eighth tile spot).

- **Standard, editable roles (0.5.0 tester build, 2026-12-31; [ADR 0030](./docs/adr/0030-standard-editable-roles.md)).**
  11 role templates in one role list shared by desktop sign-in and server accounts; shops change
  them or add their own (Qt Users & Permissions **Roles** tab, Server Accounts **Edit Roles...**).
  People may hold several roles. New permissions Prices, Make changes and Everyone's time are
  enforced on the server, which refuses routes without a no-price view (`NEEDS_PRICES`).
  **API contract 2:** update the server and every desktop together; this desktop asks for a server
  update on a contract 1 server, and the new server tells older desktops to update. The install guide's HTTPS
  check now uses `/v1/compatibility`. Upgrades: access schema 2, `erp_auth` schema 5.
  Open choices are listed in the ADR (Office keeps own-time only).

- **Training refresh activated (2026-12-30, 0.4.9).** Google Drive SQLite remains
  the only source of shop work. The training API and local backup now use a matching
  copy of the database and current documents, excluding old automatic backups.
  No changes sync back to the shop.
  **Standard setup since 2027-01-01:** the staged copy
  [became the standard setup](./docs/linux-server-install.md#making-a-staged-copy-the-standard-setup)
  (database `open_erp`, documents in `/srv/open-erp/documents`, no `APPDATA`), so server
  commands need no profile prefix. Both paired backups around the switch verified. The first
  trial is kept as `open_erp_first_trial` and `/srv/open-erp/documents-first-trial`, with the
  old staged profile and the previous settings; delete them after a week of verified backups.
  Paired backups verified before the switch and again before the API restarted.
  Checked HTTPS, timer, local Retry, desktop sign-in and Backup Status passed.
  This PC had remembered the first trial at the same URL. After confirming both
  workspace IDs, the operator backed up the mapping and updated only this server's
  expected ID, keeping certificate trust intact. Never accept an unexplained change.

- **Qt Administration and IT & Systems (0.4.10 tester build):** two sidebar
  groups reuse Database and Help commands. The server's business Admin role and setup
  administrator flag are independent. Setup-only accounts can sign in without a business
  module. The API now lets them read the idle timeout, not change it. The training
  server remains on 0.4.9: both use contract 1, but Qt warns and locks IT-only
  sessions after five idle minutes on that server. No new roles or schema changes.

- **0.4.9 published and installed on the training server (2026-12-30):** the server
  moved from `c4182c8` to `v0.4.9` (`ad1de2e`). Database and document backups verified
  before and after the upgrade. Checked HTTPS returned the expected 401 without login;
  `/v1/compatibility` returned API version `1`, contract 1, oldest accepted contract 1.
  The owner updated one desktop to 0.4.9 and signed in to the training server.
  The operator reported that Material Recall worked for existing and newly saved
  training jobs. **Next:** check the first monitored nightly run (2026-12-31 02:30 EST)
  in the journal and **Database > Backup Status**.
  No production move or automatic Drive upload.
  Back up the shared workspace and update its PCs together. Do not reopen an upgraded
  workspace with 0.4.8.

- **erp-api tests on PostgreSQL (2026-12-30, development only):** setting
  `OPEN_ERP_TEST_POSTGRESQL_BIN` to a PostgreSQL bin folder runs the erp-api tests on a
  throwaway local server with a fresh database per test
  ([Testing on PostgreSQL](./packages/erp-api/README.md#testing-on-postgresql)). The phase 4
  checks that were still pending all **passed on PostgreSQL 17.12** (12 tests: Save As drawing
  copies, Folder Cleanup with its real `pg_dump` snapshot, Crystal Ball reports, record-folder
  moves, calibration PDF viewing and Sales). New test: Metrology files calibration PDFs under
  `400 QUALITY/CALIBRATION CERTIFICATES/<tool>` and Office and the Shop Floor view them through
  the file API. The whole erp-api folder on PostgreSQL: 247 passed, 4 skipped (two tests lost
  their loopback connection once while another test run shared the PC, then passed alone). The
  first run's 6 failures were tests reading the SQLite file. Two now check both backends
  (recovery output, Owner Export from PostgreSQL). Four that check the SQLite backup folder
  are marked `sqlite_only` and skipped on PostgreSQL. **Full suite** (SQLite, `--workers 2`):
  4,399 passed in 25 groups, none failed; the same 2 optional Restic/rclone tests skipped.

- **Build tools pinned (2026-12-30, development only):** every PC and release build now uses
  Python 3.14.7 (`.python-version`) and the exact library versions in `constraints.txt`;
  `packaging\build.ps1` stops and `tests\test_build_pins.py` fails on any difference (Open work:
  "Pin the build tools"). The programming PC moved from Python 3.12.10 to 3.14.7 with the same
  library versions; on its new `.venv` the **full suite passed 4,398 tests in 26 groups**
  (`--workers 2`, about 8 min), none failed; the same 2 optional Restic/rclone tests skipped.
  The dev PC still has to check its `.venv` against the pins.

- **Server/desktop version check (2026-12-30):** Open work item 11 phases
  1-3 shipped in 0.4.9. The server and the
  desktop share a contract number (`erp_api.compatibility.CONTRACT`, 1) and refuse a mismatch
  with 426, naming the side to update. A desktop newer than its server holds its updates and
  offers the matching release (label file `OpenERP-contract-<n>.txt` on each release), and
  setup administrators see which newer versions tried, after the right password.
  [How it works](./packages/erp-api/README.md#version-compatibility),
  [update order](./docs/linux-server-install.md#updating-open-erp). Nothing tested against a
  real older or newer installed build yet. **Full suite:** 4,392 passed in 26 groups
  (`--workers 2`); 2 optional Restic/rclone tests skipped (not set up on this PC). The one
  failure was real: Owner Export refused the new `erp_newer_clients` table; it is now
  server-only like the other sign-in tables, and all 250 erp-api tests passed after the fix.
  **First unattended backup checked:** the
  2026-12-30 02:30 EST run succeeded (verified snapshot, 14-day retention, API active).
- **Owner Export (2026-12-29, development only):** [Offline procedure](./docs/postgresql-server.md#owner-export).
  The server command exports ordinary current files, a part-number finder, SQLite and
  readable JSON. Keep available files and report missing/changed links (exit 3). The
  business ID stays; the exported root, cleanup records and JSON get a new folder ID so
  a remembered server folder cannot redirect the copy. Disposable Windows PostgreSQL 16.2
  round trip: 3,393 rows moved in 105 tables, post-move work recovered from both formats,
  12 documents, 3 indexed parts, 15 links verified after relocation with the source offline.
  256 targeted tests passed. **Full suite with this work:** 4,379 passed in 25 groups
  (`--workers 2`). One legacy Tk inspection Ctrl+R test lost keyboard focus under parallel
  load; all 50 tests in its file passed alone. The two optional Restic/rclone integrations
  were skipped because the tools were not on this PC; the backup change only restructures
  the inventory and registered-folder lookups. Opening the export with Qt's local workspace
  worked (edit kept after reopening). No training or production changes. Recheck the export
  in the full document rehearsal. Next development item: client/server compatibility
  (item 11); its plan is agreed and written there.
- **Earlier cutover safeguards (2026-12-29):** ADR 0029 phases 1-4 are implemented.
  Next: check the first unattended backup and verify the remaining workflows on a
  disposable PostgreSQL workspace (see **Open work**). No production move or release.
  **Full suite:** 4,373 passed in 25 groups, none failed or skipped (`--workers 2`,
  11 min 2 s), including disposable Restic and rclone. The first run exposed a Windows
  reset checking an unserved backup route; the test now checks both 404s without a body.
  A later parallel run paused in the legacy inspection Ctrl+N test; all 31 tests in
  its file passed alone before the clean full run. The tour's 21 Qt pages were refreshed;
  all 49 image sizes were within 2% of `v0.4.8`. The legacy pages and checklist are unchanged.
  [Desktop retirement](./docs/postgresql-server.md#retire-the-original-desktop-copy) is
  implemented and tested with disposable files only. No live or training data was changed.
  `move` prints the source fingerprint. The separate `retire` command runs on the original
  PC only after production verification, never during a rehearsal. Old PCs must be updated
  and synced; making the Drive tree read-only is still an operator step. 230 targeted
  retirement checks passed (failed renames, late sync, recovery, chooser and guide tests).
  **Sales is implemented** (`sales-documents` in `/health`). Qt opens the customer's
  tagged folder under the document root via the API, sends back edits and exports Word
  copies. The separate [copy-sales command](./docs/postgresql-server.md#copy-legacy-sales-files)
  verifies old files and tags without deleting originals. 111 focused tests passed on this
  PC, including authenticated SQLite, Qt, legacy Tk, transfer failures, retirement, server
  pins and user guide. The customer package wheel contains the original template.
  **Local Restic backup enabled on the training server** (cutover step 7). 40 focused checks passed
  with real disposable Restic 0.20.0 on Windows, simulated PostgreSQL tools and a simulated
  systemctl. Two document versions restored; unchanged data was reused, 14 daily points
  retained, pending and unrelated snapshots preserved.
  **Training rehearsal passed (2026-12-29)** on `c4182c8` with a temporary backup code
  overlay and separate systemd unit, not a server update. Timeout recovery and HTTPS
  checked; 1.75 s stop/start, 2.13 s scratch restore/compare. All 105 public tables,
  22,849 rows, 18 files and workspace IDs matched. Only 4/236 linked folders were present
  and 1/10 certificate hashes verified in the training source and restore. Not a cutover
  sign-off. A separate Google Drive web round trip restored two synthetic revisions
  byte for byte with offline test keys.
  No training or live data went to Drive. Next: independent backup storage, approved
  unattended transfers and a full server recovery rehearsal (step 7). PostgreSQL
  workflow checks (including Sales) and migration rehearsal remain pending.
- **Direct Drive rehearsal passed (2026-12-29, synthetic files only).** The training
  host has verified rclone v1.76.1 and a private `erpdrive` remote (`drive.file`).
  Two dummy revisions restored exactly after taking the local test repository offline.
  Full remote check passed, pending excluded, no duplicates on retry, HTTPS and timer
  active. 47 focused checks passed locally. The temporary service was removed; **no
  automatic upload or ERP data transfer is approved**.
- **Drive sign-in replaced after the rehearsal (2026-12-29).** The operator confirmed
  Personal mode for one account. Restricted read-only checks, automatic renewal after
  simulating a stale access cache, and a new process using the saved connection passed.
  The repeat dummy drill on this client passed: two verified points, pending excluded,
  same IDs on retry, full Drive check and exact restores without the local test repository
  or its key. HTTPS and timer active afterward. Recheck access on or after 2027-01-06.
  See the [off-site guide](./docs/linux-server-install.md#optional-off-site-copy-with-rclone).
- **Both recovery passwords verified (2026-12-29).** The independent local copy
  opened the local repository without the service credential. **Keep the permanent
  `Open-ERP-Backups` Drive folder; do not delete or reinitialize it.** It contains
  one synthetic snapshot only. On a separate Windows PC the operator downloaded it
  from Drive, matched the snapshot reference, checked all data and restored the exact
  80-byte file using the independently held off-site password, without the server.
  That password is not installed on Linux. No ERP uploads or scheduled transfers.
- **Local Backup Status and Retry enabled on training (0.4.9, 2026-12-30).**
  The setup administrator saw the initial sign-in warning (no monitored history).
  One desktop Retry ran the paired job once, verified the snapshot and applied
  14-day retention. The desktop matched the journal, Retry disabled,
  the request cleared, the watcher returned to waiting and checked HTTPS passed.
  The nightly timer is unchanged. No off-site monitoring, uploads or external alerts.
  [Operator setup and checks](./docs/linux-server-install.md#optional-backup-status-and-retry).
  A failed start, interrupted monitored run and genuinely missed night still need
  a separately approved drill on a disposable setup.
- **Nightly job activated after the rehearsal (2026-12-29).** The existing enabled
  `open-erp-backup.timer` now runs the paired job. First manual service run verified
  snapshot `9291f980`, 14 daily points configured, API responding over checked HTTPS.
  Next due 2026-12-30 02:30 EST. **First unattended run checked (2026-12-30):** the timer
  fired at 02:30, verified snapshot `b4fb3455`, applied 14-day retention and exited 0; the
  API stayed active. Check later runs in
  `sudo journalctl -u open-erp-backup -n 50 --no-pager`: a new verified ID, applied
  retention and successful exit. The [0.4.9 upgrade](./docs/linux-server-install.md#updating-open-erp)
  verified a paired backup with the temporary helper and another with the release helper.
  Both applied 14 daily recovery points and exited 0. The old compatibility folder was
  left in place but is no longer used by the service. Do **not** reinitialize
  `/srv/open-erp/restic` or replace its password.
- **Previous step (2026-12-29, ADR 0029 phase 4):**
  Quality Builder, Shop Board documents, PO supporting files, Finance files and Document
  Inbox are implemented together. No deployment or real data move.
  **Phase 4 is built.** Next: verify the latest areas on disposable
  PostgreSQL, then work through the pre-migration safeguards in **Open work**.
  Keep the training server unchanged until a separate update is approved.
  - **Folder moves after renames** (`record-folder-moves` in `/health`): Qt asks after
    saving a contact, part, PO or traveler. The host proposes and rechecks the move,
    including the saved version, tag, destination and permissions. The audit, descendant
    folder links and Material Recall workbook paths change together. No shared drive
    needed. Declining or failing to move leaves the record saved. File Explorer still
    needs a local folder. Metrology's **View PDF** downloads a private copy.
  - **Checks:** 83 focused tests passed on SQLite, including all four Qt workflows
    without a mapped drive, concurrent edits, blocked moves, failed audit, failed
    rename, rollback after a failed commit, Material Recall, Metrology and the guides.
  - **Folder Cleanup** (`folder-cleanup` in `/health`) runs on the API host. Admin only;
    each delete or flag must match the scan's folder version and current eligibility.
    The version covers the entire tree, not just the first 100 files shown by Qt's
    **Show Contents...**. Changes are audited; blocked folders allow neither action.
  - **Crystal Ball reports** (`crystal-ball-reports`): the API works out and files each
    pricing analysis as a new PDF/JSON pair (`-02` for a second save that day). A copy is
    saved to Downloads. Stock labels come back as a PNG and PDF and are not filed.
  - Checks on SQLite: 84 focused workflow tests passed, then 56 overlapping cleanup,
    guide and toolkit checks passed after the final recheck change. Includes a file
    added after review, an edit beyond the preview and an unlisted folder. Passed on
    PostgreSQL 17.12 on 2026-12-30, including the pre-delete `pg_dump` snapshot.
  - **Part Builder > Save As** (`part-drawings` in `/health`) checks the original
    drawings and proposed revision before creating a build. The API copies each checked
    version on the host. A partial failure leaves the new build open with a warning.
    13 targeted tests passed on SQLite, including authenticated file routes and Qt
    without a shared drive. The API tests passed on PostgreSQL 17.12 on 2026-12-30.
- **Previous step (Finance files and Document Inbox):**
  - Qt uploads receipts, supplier credit memos, bank evidence and invoice payment documents
    through the [file API](./packages/erp-api/README.md#document-files). Records keep the
    returned links. Interactive reconciliation reports download verified attachments into
    the chosen export folder. Resolve invoice folders **after** closing the snapshot's
    database connection: the lookup opens another connection.
  - **Document Inbox** (`document-inbox` in `/health`) lists nested files and copies the
    selected version to a saved part build, PO, job or contact on the API host. Removal
    requires confirmation and a fresh check of both copies. Changed scans stay in the inbox;
    removed originals go to the 90-day recycle area. No mapped folder is needed.
  - **Checks:** 89 targeted tests passed. Seven authenticated scenarios also passed on
    disposable PostgreSQL 17.11 databases (33 schema steps each), covering Qt uploads and
    viewing, report export, Inbox permissions, version conflicts, retry and audit failure.
    Temporary servers and data removed.
  - **Documentation:** updated the affected READMEs, server notes, user guide and Qt tour.
    The offscreen generator refreshed 21 Qt pages. All 49 image sizes were within 2% of
    `v0.4.8`; legacy pages and the legacy checklist were unchanged.
  - **Full suite:** 4,308 passed, none failed or skipped (`--workers 3`). The Qt balloon
    draft test now opens and closes the real dialogs so cleanup runs before Scan Callout.
    The inspection results test uses `no_shared_drive` instead of patching a removed
    folder lookup and checks that the job has a workspace key but no local path.
- **Previous step (ADR 0029 phase 4: PO supporting files):**
  - Qt **Change Quantity**, **Change Due Date** and **Cancel / Review Line** use the same
    `document_panel.file_documents` uploader as **Customer Documents**. The existing file
    routes check access and return the actual stored names for line history. No new routes
    or schema. A failed upload stops the line change; successful uploads stay with the PO
    even if the change is refused. **Documents...** (open local folder) and folder moves
    after renames are separate from attaching and opening files in the list.
  - **Checks:** 54 targeted tests passed. All four PO attachment scenarios also passed
    through authenticated APIs on disposable PostgreSQL 17.11 databases (33 schema steps),
    including a partial upload, retry, filename conflict, role denial and audit. Test
    servers and data removed.
- **Previous step (ADR 0029: Shop Board drawings and card documents):** This finishes
  the Qt phase 3 list; phase 4 is still in progress.
  - `ApiClient.shop_board_documents` uses
    [`/v1/generated/shop-board/sources`](./packages/erp-api/README.md#generated-documents)
    (`shop-board-documents` in `/health`). The host checks the active PO line or component
    and its revision, then lists readable PDFs. Board-only `separate_jobs=True` keeps
    another line's traveler and a previous revision's job off the card. Packets are unchanged.
  - Qt's `kanban_board.py` uses private viewing copies, checked against the listed version.
    **Reload** looks again. No shared drive or desktop fallback. The panel ignores a late
    result after a reload or card switch; document errors do not hide board history.
  - **Checks:** 89 targeted tests passed (board, documents, permissions, packet gathering,
    Qt, toolkit boundaries and static names). Three authenticated cases passed on disposable
    PostgreSQL 17.11 with 33 schema steps: access and stale cards, a moved component job on
    a release, and duplicate-part lines plus a revision change. Test servers and data removed.
- **Previous step (2026-12-28, ADR 0029 phase 4: Quality Builder steps 2 and 3):**
  All three steps are implemented and tested on `wip/qb1-job-workbooks`.
  - `inspection_front_end/plan_service.py` and `erp_api/inspection_plans.py` handle
    [reusable plans](./packages/erp-api/README.md#inspection-plans), working drawings, stock
    and custom images. Requires `inspection-plans` in `/health`. Save checks the workbook's
    sha256 or creates a new file; Save As never replaces one. Saving the standard plan fills
    waiting jobs on the API host, with a separate audit entry or warning for each change.
    Resolve records before `files._apply`; do not call the database inside its callback.
  - Qt's `quality_files.py` shares the workspace browser and private viewing copies across
    Plan, Inspection and In Process. Plan JSON and drafts use document-root-relative keys;
    job JSON keeps workbook-relative links. Do not save a downloaded copy's path. Editing
    the working PDF uses Send Back; the customer original stays in `DRAWINGS`.
  - **Step 2 checks:** 84 targeted API, workbook, Qt, toolkit-boundary and static-name checks passed,
    including recovery, version conflicts, viewing without a shared folder and images at
    the top of the library. Both authenticated plan cases also passed on a disposable local
    PostgreSQL 17.11 cluster with all 33 schema steps. No live data or training server used.
  - **Step 3:** `master_qt/quality_results.py` uses
    [`/v1/generated/inspection-reports`](./packages/erp-api/README.md#generated-documents)
    (`inspection-reports` in `/health`). The API makes both reports from one reviewed job
    version, or the asset list alone. It rechecks the version under the workbook lock inside
    `files._apply`, after rendering. Only readable calibration PDFs are attached. Gaps reach
    both the report and operator. The PC verifies its copies against the filed versions.
  - **Step 3 checks:** 88 targeted tests passed, including real PDF contents, packet discovery,
    permissions, paired rollback, stale jobs, Save As and Downloads without a shared drive.
    Three scenarios also passed with authenticated requests on disposable PostgreSQL 17.11
    (33 schema steps): historical evidence and gathering, access and audit, replacement and
    rollback. The test API, cluster and workspaces were removed.
- **Previous step (2026-12-28, ADR 0029 phase 4: Quality Builder step 1,
  job workbooks through the server):** Committed to branch `wip/qb1-job-workbooks` (not `main`;
  the training server still runs `c4182c8` from `main`). Quality Builder's move is split into
  3 steps: (1) job workbooks, (2) plans, drawings and images (`fill_waiting_jobs` moves to the
  server), (3) reports. Step 1 code (`0142566`), testing (`0d30392`) and documentation
  (`d5b6c53`) are complete. Not yet deployed.
  - **Server:** `inspection_front_end/job_service.py` (read/save a job by key, sha256 version
    check, batch check, certificate attach) and `erp_api/inspection_jobs.py` (routes; every
    save records the Material Recall link, `_record_material`, and returns a warning note if
    that fails). `ApiClient` gained `inspection_job`, `open_inspection_job`,
    `save_inspection_job`. Job keys are POSIX paths relative to the document root, and the
    version is the workbook's sha256 (`document_store.file_sha256`).
  - **Qt client:** `master_qt/job_store.py` is the one doorway to server-held jobs (`read`,
    `open_job`, `current_version`, `save`, `save_in_background`). Rewired:
    `quality_builder` (Load Job now shares `InspectionBrowser` with plans), `quality_inspection`,
    `quality_in_process`, `production_counts`, `phone_tag`, `quality_results`,
    `material_recall`, `material_planner`, `shell`, `kanban_board`, `batch_travelers`,
    `job_builder`, `master_schedule`. Load Job needs a workspace (no server, no Load Job).
  - **Tests:** all 70 in `test_quality_builder.py` passed, including navigating the real
    `JobBrowser`, measuring without a local document folder, retrying a disconnected recovery
    save and retaining old PC-based drafts that cannot be reopened. Restoring a draft queues
    the Inspection tab start-up on a 0 ms timer; the test `api` fixture now runs
    `app.processEvents()` before its server stops, or the next test gets a "Resume Inspection"
    pop-up from a dead server.
  - **Full suite:** 4,282 passed, none skipped, in 25 groups with
    `.\.venv\Scripts\python.exe .\tests\run_parallel.py --workers 3` (399 s). The default run
    first had two WinError 5 snapshot renames and the Tk visual-check focus failure; all three
    passed in isolation before the clean run. The documentation pass refreshed the bundled
    tour (21 Qt pages, 49 total), including a **Load Job** hotspot on Job Info. All 13
    guide and tour tests passed after the refresh.
  - **Extra checks on throwaway data:** raced version-checked job edits against count edits
    from two API clients 62 times. Each time one saved and the other got a 409. This does not
    cover unversioned measurement saves. With the client's job-folder lookup disabled, 33 of
    34 checks passed; the other expected a picture that correctly showed `Missing: b2.png`
    until step 2. Verified separately that editing the job preserved its image link, the
    picture returned on reconnect, and both report actions explained the folder requirement.
  - **Notes:** each server save holds the write lock about 0.2 to 1 s and writes an audit row;
    making a new job runs `rglob` under the lock; measurement saves are last-writer-wins, but
    `current_version` catches a stale copy; old recovery drafts (from before this change) are refused;
    `sync_inspection` dropped its traveler parameter; never touch the database inside a
    `files._apply` callback. Step 2 removed the PC's folder lookup from job loading.
  **After an approved server update:** try a traveler scan, a measurement, Material Recall
  and both Results actions on a test job from a PC without the document folder.
- **Stopping point (2026-12-28, ADR 0029 phase 4: material certificates):** The training server
  was updated to `201dd93` and the owner opened Material Recall from a PC; it worked. The owner's
  plan for moving the real data is in Open work ("Move the real data to the server"); it starts
  with phase 4, one area at a time. First area, Material Library: no certificate action needs
  the document folder on the PC any more. Registering sends the PDF's contents when the PC
  can't see the folder. **New Material Line** sends the shared certificate's stored path and
  sha256 (`ApiClient.register_material_line`). **Open PDF** (Material Library and Material
  Recall) downloads a copy (`master_qt.material_certificates.certificate_copy`, an
  `opened_files.read_only_copy` that is never offered back, refused if its sha256 changed).
  **Material Label** is made by the API (`POST /v1/generated/material-label`, `/health` feature
  `material-labels`; older servers get "cannot make material labels yet") and filed in the
  `Labels` folder beside the certificate, a new files area "material labels" that Material
  Library writes and the certificate's readers read. Printing the same tag again reuses the
  filed label, as before. Still on the PC: Quality Builder's Save Job reads the certificate PDF
  (`quality_builder.py`, next area) and the frozen Tk screen writes its own labels.
  Tests: 122 targeted (erp-api generated and files, material-certificates) and 25 Qt passed;
  full suite 4,275 passed.
  **Next:** update the training server, try the certificate actions from a PC, then phase 4's
  Quality Builder area.
- **Stopping point (2026-12-28, Material Recall):** The training server runs `f3a74e2`; the
  owner made documents from a PC over Tailscale and they were filed on the server. Tryout bug
  fixed: Load Part Build for another customer's build did nothing in Quote Builder and PO
  Builder. `part_search.ask_to_switch_customer` now explains that a quote or PO links only its
  own customer's builds, and offers to switch customer when the record has no lines. New owner
  request, **Material Recall** (a second tab in Material Planner; the Plans tab is unchanged):
  scan or choose a Material Library certificate and list every job that used it. Owner
  choices: a database index plus a one-time Rebuild Index, exact certificate matches only,
  plan lines shown as "Planned", no export yet. Built: material certificates schema v7 table
  `inspection_certificate_links` (in the recovery export) and
  `material_certificates.inspection_links` (store and workbook scanner); `erp_api.material_recall`
  (`GET /v1/material-certificates/{id}/uses` merges Quality Builder links, saw scans and plan
  lines into one row per job, `PUT /v1/inspection-certificate-links`, `POST
  /v1/inspection-certificate-links/rebuild`, `/health` feature `material-recall`); Quality
  Builder Save Job records the job's certificate (a failure keeps the save and suggests Rebuild
  Index); the Qt tab `master_qt.material_recall`. Rebuild refreshes only the workbooks it reads,
  keeps rows for workbooks it can't see or read, and never replaces a newer Save Job row.
  Limitation: on a server, Rebuild reads only the server's document folder, so jobs kept on a PC
  are listed once Quality Builder saves them, or after the documents move (ADR 0029 step 5).
  Tests: 383 targeted; full suite 4,268 of 4,272 passed in 25 groups. The other 4 were the
  Windows "Access is denied" (WinError 5) rename of a fresh snapshot folder, in snapshot tests
  of erp-api, master-front-end and part-builder; all 4 passed when rerun alone. A throwaway
  PostgreSQL 17 database ran the v7 schema, Save Job records, Rebuild Index (twice, same
  result) and `certificate_uses` with an inspection, a saw scan and a plan line.
  **Then:** the training server was updated to `201dd93` and Material Recall worked from a PC.
- **Stopping point (2026-12-28, the API makes documents; ADR 0029 phase 3):** Owner decision,
  before moving the real data: the server makes and files the documents Open ERP prints. If
  the ERP folder can't be used, the person may **Save on this PC only** (`?file=false` returns
  the document unfiled). Built: `erp_api.generated` (`/v1/generated/*`, `/health` feature
  `generated-documents`) for quotes, cut sheets, tool build sheets, invoices, packing labels
  (the PDF and its PNG folder, replaced as a whole), travelers and document packets, with
  `ApiClient` `generate_*` and `*_pdf` methods; the Qt screens use
  `master_qt.generated_files.generate_documents`. Packets: the API lists the saved PDFs the
  role can read, the person checks them, and the API combines only files it gathered that
  haven't changed. Invoice packets are new versions; a traveler packet is one file in the
  job's `DOCUMENT PACKETS` folder (no more Save As). Toolkit-free combining moved to
  `qms_common.pdf_combine`, so `qms_common.generated_files` and `qms_common.pdf_packet` no
  longer load Tk into Qt. Differences from before: replaced files and documents deleted from
  the packet list go to the recycle area; messages show folder-relative paths; on a server,
  packet files the role can't read are left out with a warning. Still on the PC at that point:
  the Shop Board card's document list and Quality's reports (both since moved on the work
  branch), and the frozen Tk packet dialog. The original phase 3 work is on the training server
  since 2026-12-28; the owner's tryout from a PC over Tailscale passed.

- **0.4.8 published (2026-12-28):** The connection-code button (next bullet) reaches the other
  PCs through the update check. Built and published from the owner's programming PC as the
  standard Latest (see Latest tester release). No schema change from 0.4.7; the API version is
  still `1`. The training server's `eed1abd` differs from `v0.4.8` only in docs, the tour and
  the desktop version number, so moving it to the tag is optional. This build used the
  programming PC's Python 3.12.10; 0.4.7 and earlier used the dev PC's 3.14.7. Decided: pin
  the build tools for both PCs, starting on the dev PC (Open work: "Pin the build tools").
  **Next (owner's request):** talk through moving the real shop data, database and documents,
  to the server (Open work: "Next: move the shop workspace to the PostgreSQL server"), then a PC
  in the shop with a code, the restart check, phones and invites.
- **Stopping point (2026-12-28, connection codes for new PCs):** Phase 1 of the connection
  wizard is built, committed (`eed1abd`) and worked against the shop's server over Tailscale
  (tryout at the end of this entry). An administrator
  shares a code like `open-erp://192.168.68.73:8443?ca-sha256=<64 hex>`, from **Database >
  Server Accounts... > Connection Code...** (checked against the server first, with a Copy
  button) or from `make-certificates.sh`'s output. On a new PC, the chooser's **Private Server**
  tab has **Connection Code...**: paste, **Check Code** ticks off four steps (read the code,
  reach the server, check the certificate against the code, save it on this PC), then
  **Continue to Sign In** fills in the server. The server's new route
  `GET /v1/connection/certificate-authority` is open before sign-in (`OPEN_ROUTES` in
  [app.py](./packages/erp-api/src/erp_api/app.py)); it reads `OPEN_ERP_CA_CERTIFICATE` (default
  `/etc/open-erp/tls/shop-ca.crt`, which the training server already has) on each request and
  sends the certificate only, or 503. The PC checks the download's SHA-256 against the code,
  then makes a normal checked connection with it
  ([connection_code.py](./packages/erp-api/src/erp_api/connection_code.py)), and `ServerProfiles`
  saves it per server in `server-authorities.json` beside `server-workspaces.json`, never in
  Windows' trusted list; `ApiClient.for_server(url, authority=...)` then trusts only that
  authority for that server. Forgetting a server removes both. Tk signs in with a saved
  authority too (shared `connect_server`) but has no code button. Tests: 73 targeted, 751
  erp-api and master-front-end, 29 Qt; full suite 4,240 passed. The full suite first failed
  `test_self_test_opens_every_module_and_restores_dialogs[1]` ("did not answer within 10
  seconds"): the earlier run's shell stayed registered (`module_registry._open_module`,
  `theme._listeners`) until the next shell replaced it after the self-test's local API had
  started, and a garbage collection on the API's thread then freed 16 Tk variables, each
  waiting a second for a Tk main loop. The test now frees earlier shells on the main thread
  first. A demo against a real local HTTPS server failed a wrong
  fingerprint at step 3 and a closed port at step 2 (with the Tailscale hint), passed the right
  code and signed in, and added nothing to Windows' store. Written up in the Linux guide
  (steps 9 and 13, Tailscale, Troubleshooting), the READMEs and the user guide. **Tryout (same
  day):** the owner updated the training server to `eed1abd`
  ([Updating Open ERP](./docs/linux-server-install.md#updating-open-erp); no `api.env` change),
  and its route sent the authority whose SHA-256 is in the code. The owner's programming PC,
  outside the shop with Tailscale as its only route to `192.168.68.73`, started with no saved
  server and no copy of the authority in any Windows certificate store. In the Qt client, run
  from source because the 0.4.7 installer had no code button, pasting the code ticked all four
  steps, and **Continue to Sign In** plus the owner's own sign-in opened the training workspace.
  Afterwards `server-authorities.json` held the authority for `https://192.168.68.73:8443` (same
  SHA-256), `server-workspaces.json` held its workspace ID, and Windows' stores still had no
  copy (searched by thumbprint). **Database > Server Accounts... > Connection Code...** on the
  same PC then showed the same code. Every request in the check goes to port 8443, which
  `group:open-erp-remote` reaches. 0.4.8 (above) brings the code button to the other PCs.
  Next: a PC in the shop with a code, the restart check and phones, then invites.
- **Remote tester connected (2026-12-27 evening):** Tailscale access rules are saved and
  written up, with placeholder emails, in the Linux guide's
  [Access rules](./docs/linux-server-install.md#access-rules). The owner and Tailscale admins
  reach the server on every port, members reach only their own devices, and
  `group:open-erp-remote` reaches `192.168.68.73` on `tcp:8443` only; the policy's `tests`
  check that. User approval is on. The remote tester, a Member in that group, installed
  Tailscale, the shop certificate (emailed, SHA-256 check code by phone) and Open ERP, and
  signed in from outside the shop. From their PC, `Test-NetConnection 192.168.68.73` succeeded
  on port 8443 and failed on 22. The server's `tailscale status` lists their PC and the dev
  PC's doesn't, as the rules intend. Their server account has the Admin role, isn't a setup
  administrator and is linked to their employee; they skip the document commands that use a
  folder on their PC. Tailscale bills per person, not per device; the server shares the
  owner's seat. Next: the owner's own devices from outside the shop, a server restart check,
  and phones.
- **0.4.7 published (2026-12-27):** Clicking a Shop Board card slides details in
  beside the board and keeps the selected column in view. Dragging doesn't open or switch
  details. Esc restores the full width. With Part Builder access, right-click a part in
  Master Schedule (By Job, By PO lines and components, Blankets) or Job Builder (PO Lines
  and manufactured components) for **Open in Part Builder...**. Back returns to the review
  with staged component edits intact. No API or schema changes from 0.4.6.
- **Stopping point (2026-12-27, remote access through Tailscale):** The shop server joined a
  Tailscale network on the Standard plan, owned by the company email account (the free
  Personal plan is for non-commercial use). It offers only its shop address
  (`192.168.68.73/32`; route approved, key expiry disabled, IP forwarding off,
  `--accept-dns=false`), so remote PCs keep the same Server URL and certificate. The dev PC,
  with Tailscale on, reached the API through it: the connection came from its Tailscale address,
  `tailscale ping` went direct over the shop network, and Open ERP signed in. Tailscale's own
  `ts-input` rule accepts everything on `tailscale0` ahead of ufw, so step 11's range doesn't
  apply there and SSH is reachable too. Written up in the Linux guide's
  [Working from outside the shop](./docs/linux-server-install.md#working-from-outside-the-shop-tailscale).
  Next: try it from outside the shop (the owner's programming machine, or a phone with Wi-Fi
  off), then write Tailscale access rules (everyone else reaches port 8443 only) before inviting
  the remote tester.
- **0.4.6 published (2026-12-26):** Built and published from the dev PC as the standard
  Latest at the time. The first attempt, on another PC, was stopped: a
  Windows file lock interrupted its dashboard run, and the stopped rerun reported 12
  infrastructure failures, including Python subprocesses exiting with code 3221225794. The
  training server's `61e366f` has the same server code as `v0.4.6`. Next: update the shop
  PC to 0.4.6 and try its file lists against the training server.
- **Stopping point (2026-12-26, the API serves document files):** Owner decision
  ([ADR 0029](./docs/adr/0029-api-serves-document-files.md)): screens reach the document folder
  through the API in both modes, not a network share. Phases 1 and 2 of 5 are built. The API's
  `/v1/files` routes (`erp_api.files`) list, download, add, send back (sha256 `If-Match`), move
  and delete files and find or make a record's folder. Each area follows its screens' roles;
  deletes and replaced versions go to a 90-day `.open-erp-recycle` area; changes are audited, and
  downloads only for finance and employee files. The Qt record file lists (Part Builder drawings,
  PO customer documents, job documents and employee files) use it through `ApiClient`: **Open**
  downloads a private copy (`master_qt.opened_files`) and changed copies are offered back.
  Opening a job no longer makes its folder; the first added file does. The training server
  now runs `61e366f`. Two source windows on one PC verified Job Documents upload, edit,
  reopen, conflict handling with **Add As New File**, and removal. The server retained both
  edits separately and recycled the removed copy. The installed 0.4.5 client signed in but
  looked for local files. Next: test 0.4.6 on a second PC, back up documents separately and
  continue with phase 3 (generated documents); see Open work, move item 8.
- **Stopping point (2026-12-25, shop server install):** The shop server ran all 15 steps of the
  [Linux server install guide](./docs/linux-server-install.md) with a **training copy** of the
  workspace: Ubuntu 24.04.5 with the HWE kernel, PostgreSQL 17 with peer sign-in, Open ERP at
  `47d36fc`, the API service, firewall, shop certificate and nightly backup timer, a backup and
  restore drill and a restart test. `server_migration check` and `move` moved 22,806 records in 104
  tables. The shop PC trusts the shop certificate and signed in from the **Private Server** tab.
  The live workspace is still the Google Drive SQLite file. The server's document folder
  started with only the root marker. The shop's Netgear now runs in Access Point mode under the main
  Deco (2026-12-24). The guide,
  [shop-server-hardware.md](./docs/shop-server-hardware.md) and
  [postgresql-server.md](./docs/postgresql-server.md) carry the corrections: the HWE kernel for
  the board's network ports, a check for a minimized install, matching a source-run desktop's
  commit, linking the first administrator to an employee, copying only the document root marker
  for a trial, Windows' own HTTPS tools refusing the certificate, and signing out before the
  restart test. On 2026-12-26 the second PC connected too (step 9C done; its tips are in the
  guide). Next: the server follow-ups (Open work).
- **Stopping point (2026-12-24, after 0.4.5):** Qt Invoice Builder and Job Builder group
  packet PDFs by category. Invoice Builder keeps each combined PDF under the customer's
  `INVOICES/<year>/DOCUMENT PACKETS/<number> - <invoice ID>` folder and opens a verified
  Downloads copy. **Saved Packets...** finds versions newest first across date corrections
  and recognizes the old standard filename, not arbitrary Save As paths. Job Builder still
  asks for a destination. No schema change or new release.
- **Published 0.4.5 for testers (2026-12-24):** Qt shares PO and invoice
  line layouts. Edit Characteristic
  keeps drawing text and numeric limits, with selected ISO fits, engineering symbols, image
  and PDF location drawers and a reviewed crop scan. Install the updated `master-qt` package
  on other development PCs for the English OCR model. Upgrade all workbook editors together
  so old versions do not drop the new fields. In Process filters gauges by known category.
  For opening or update problems use **Troubleshoot...** on the chooser or Help menu.
  If an older updater does not launch Setup, run the [0.4.5 installer](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/download/v0.4.5/OpenERP-Setup-0.4.5.exe)
  manually once. The updater fixes take effect after installation.
- **Review work (2026-12-24):** Shop workflow, Qt and API reviews completed. Update
  the server first and desktops to match: older v1 servers still support single-line invoicing
  checks but lack batch previews and version-checked Finance scenario saves. No schema
  migration is needed. Local shutdown waits for active requests before switching databases.
  JSON recovery now rejects unsupported or incomplete table groups. The first full run
  caught a legacy restore regression: machine names can live only in tooling assemblies.
  After the fix and an added current-registry check, all 4,159 tests passed.
  Qt PO Lines shows descriptions and remembers column order and widths. Job Builder
  folds Job Info and Assembly Components into drawers and previews a whole PO before batch
  traveler saves and PDF replacement. Quality Builder's Save Job settles pending writes and
  checks the workbook. A missing plan no longer blocks saw work: the linked workbook accepts
  material and counts. Saving the plan or reopening a waiting job adds its first matching plan.
  Plan adoption preserves the current workbook's production records. The schedule and board
  now share one snapshot, and hidden planning views defer rendering until needed.
  During development the Quality Builder test process stopped with Windows `0xC0000374`
  at the plan-editor save after 25 tests. Removing a redundant workbook read on open let
  the full file pass (62 tests); the underlying native cause is unconfirmed.
- **Server work (2026-12-23, evening):** Committed the Linux server install kit and its
  [guide](./docs/linux-server-install.md), the move of the shared sign-in, module-list and
  restore code into `erp_api`, and the Qt **Server Accounts** window (Open work, server-move
  item 10), so the owner can add everyone from a PC after the first administrator. It first ran
  on the real server on 2026-12-25 (see above). The 0.4.5 source includes the kit. The server/desktop version
  check (item 11) is still planned, not part of this tester release. Also
  pending: the snapshot-rename retry (see Earlier test-run flakiness).
- **Quality Builder shop fixes (2026-12-24):** scanning a traveler with no inspection and
  confirming Create Job failed with "The inspection workbook changed. Reload it before saving."
  New jobs used to be saved, reopened and rewritten to add the hidden ERP link, and a timestamp
  change in between (likely cloud sync) tripped the stale-file check. They are now written once
  with the link and published with `qms_common.document_store.rename_no_overwrite`; existing jobs
  keep the stale-file check. The duplicate-job search reads only each workbook's link cell
  (local median 0.935 s to 0.112 s over 162 files; not timed on the shared drive). The Qt
  Inspection Plan table again offers the Tk-style editable **Inspection Method** /
  **Indicator Method** dropdown on double-click (`MethodCombo`, `MethodDelegate` in
  `master_qt.quality_plan`), with the shared Metrology categories; typed values reach drafts.
- **Direction ([ADR 0027](./docs/adr/0027-qt-only-desktop-client.md)):** Qt replaces Tk. Tk is
  frozen: bug fixes only, no new features. Current step: make `erp_api` and `master_qt` load
  without Tk by splitting mixed logic/Tk modules. The API loads without Tk: since 2026-12-23
  `tests/test_toolkit_boundaries.py` imports every `erp_api` module (that found and fixed a leak
    through `erp_api.settings`), runs every server setup step with tkinter and the desktop
    packages blocked (that found the role seeding importing Tk's `module_registry`) and lists
    Qt's remaining Tk importers. The shared sign-in, permission, module-list and restore code
    moved from the desktop package into `erp_api` (`access`, `module_catalog`, `recovery`), so a
    server installs no desktop packages. Then close the
  remaining gaps, run a one-week Qt shop trial and remove Tk.
- **Shop server (decided 2026-12-23, [ADR 0028](./docs/adr/0028-linux-server-peer-authentication.md)):**
  Linux (Ubuntu Server 24.04 LTS, PostgreSQL 17); desktops
  stay Windows Qt. On Linux the server signs in to PostgreSQL by **peer authentication** (Linux
  account = PostgreSQL login over the local socket, no stored password), because a headless
  server has no unlocked credential vault after a restart; password logins still use the vault.
  `python -m erp_api.server_database save` (and `show`) saves the server account's connection
  after checking it can create tables and that the database is empty or already Open ERP, and
  prints the connection ID for scheduled backups. Both are covered by tests and the save command
  ran against a throwaway PostgreSQL 17; peer sign-in first ran on Linux on 2026-12-25. The install kit
  ([packaging/linux](./packaging/linux): locked server package list, systemd service, nightly
  backup timer keeping 14 days, settings example and certificate script) and the step-by-step
  [Linux server install guide](./docs/linux-server-install.md) were written on 2026-12-23. A
  clean install into a server-only environment on Windows pulled in no desktop packages and
  passed the API tests; `tests/test_linux_server_kit.py` keeps the kit in step with the code.
  The first real install, with a training copy, followed it on 2026-12-25. Use v0.4.5 or newer for the kit.
  The guide's "Known limits" lists what it does not cover yet.
- **Qt migration:** Since 2026-12-22 the update check offers the Qt client (now 0.5.3)
  to every tester; 0.3.0 (Tk) stays available for rollback. Tk stays frozen until removal.
  The installer entry point and bundle recipe launch Qt. Validate every packaged build before
  publishing. The workspace chooser remains available, so select a training
  workspace and document copy manually. The packaged `--self-test` still checks Tk, not Qt.
  The PySide6 shell now has a folding QtAwesome sidebar, a temporary Tk-style ribbon and
  View > Dark Mode. The builders, schedule, inspection, planning, finance and registry screens
  use the existing workspace services. Test writes and document generation on a disposable
  local workspace. On a private server Qt opens every screen the account's role allows (item 9
  below).
  See [master-qt/README.md](./packages/master-qt/README.md) for launch commands, tests and
  remaining gaps. Validate hardware capture, session handling and packaging before cutover;
  bundle QtAwesome's font data and licences when packaging the Qt client.
  PO Builder now supports line cancellations, rescheduling and quantity changes with evidence
  (**Change Quantity...**, Qt only: several lines at once, all or none, prices kept, never below
  shipped or invoiced). Job Builder
  adds component drafts, job documents and traveler PDF packets. **Planning & Reports >
  Shop Board** opens separately from Master Schedule in Qt. A full-access refresh of either
  closes lines after 60 days in Paid. See [ADR 0026](./docs/adr/0026-invoiced-board-column.md).
  Upgrade clients sharing a workspace together. Only Qt shows the board column as the
  Schedule status; production and billing remain separate.
  The Help menu and every Database command except the Agent API now work in Qt (cutover
  checklist items 1-14), with Tk's start-up tasks: update check, drafts, To Do and the folder
  cleanup reminder. On a private server the Database menu follows the role (item 9 below).
  Users & Permissions uses new local-only `/v1/access` routes; on a server, Server Accounts takes
  its place (item 10 below).
  Local Qt timeout now warns and keeps supported drafts before taking the configured automatic
  snapshot; unsupported dialogs and Tooling Library work may be discarded. Draft or snapshot
  failure keeps the window open. Qt PO and invoice edits, including recovered drafts, now use
  atomic checked saves through the local API. Tooling draft stale checks, Qt agent screen hooks
  and the PostgreSQL chooser remain open.
  Employee Registry groups its fields in boxes under a header and keeps an employee's files in a
  drawer that slides in from the right edge (`side_flyout.SideFlyout`, `document_panel.DocumentFlyout`);
  the owner is still reviewing that layout.
  The startup workspace chooser (owner-requested, 2026-12-23) lists workspaces by file name with
  Employee # first; **Open Existing...** carries Create Local and Example under its arrow, and
  right-click removes a list entry. It has no parent window, so it gets its own taskbar button.
- **Latest validation:** The 0.5.3 release suite on 2026-12-31 passed **4,458 tests in
  29 groups** (default workers, 9 min 30 s), no failures, two optional Restic/rclone skips.
  Separate checks on disposable PostgreSQL 17 verified the target and database name in each
  test: 12 settings, roles, documents and recovery tests plus 10 server checks passed.
  The first suite run exposed read-only temporary Git objects on Windows and a quote-history
  fixture crossing New Year in UTC before local midnight. The fixture now dates its sample
  quotes in the chart's local year; production timestamps and CPI exclusions are unchanged.
  Near New Year, a UTC-dated quote can still fall outside the local chart's covered years.
  A packaging-only fix followed the suite: Windows PowerShell could stop `git rev-parse`
  with exit code -1 after receiving the correct hash. The build now waits for Git to exit
  and checks for one complete commit ID before writing the contract label.
  The 0.5.2 release suite on 2026-12-31, after the version bump and
  tour refresh, passed **4,419 tests in 29 groups**, none failed, two optional tests skipped.
  The 0.5.1 release suite on 2026-12-31, after the version bump and
  tour refresh, passed **4,418 tests in 29 groups** (default workers, about 8 min), none
  failed, two optional tests skipped.
  The 0.5.0 release suite on 2026-12-31, after the version bump,
  tour refresh and resetting `.venv` to the pins, passed **4,418 tests in 30 groups**
  (default workers, about 6 min), none failed, two optional tests skipped.
  The 0.4.10 release suite on 2026-12-30, after the version
  bump and tour refresh, passed **4,402 tests in 25 groups** (`--workers 2`, 10 min
  55 s), none failed, two optional tests skipped. The setup-only permission check
  also passed on disposable PostgreSQL during development.
  The 0.4.9 release suite on 2026-12-30, on the owner's programming PC
  (Python 3.14.7 from the pins), passed **all 4,399 tests in 25 groups** with `--workers 2`,
  none failed; 2 optional Restic/rclone tests skipped. The version bump and release notes came
  after it and passed their targeted tests.
  The 0.4.8 release suite on 2026-12-28, on the owner's programming PC,
  passed **all 4,240 tests in 25 groups** with the default 6 workers in 4 min 10 s, none
  skipped. This includes the connection-code route, per-server trust and the Qt code dialogs.
  The 0.4.7 release suite on 2026-12-27 passed **all 4,224 tests
  in 26 groups** with `--workers 3` in 8 min 23 s, none skipped. This includes right-click
  part navigation, pending Job Builder edits and Shop Board clicks, drags and drawer layout.
  The 0.4.6 release suite on the dev PC ran **4,220 tests in 26
  groups** with `--workers 3` in 9 min 11 s, none skipped. 4,219 passed; the Qt document
  folder relocation test timed out again (`test_document_menu.py`, as on 2026-12-24) and
  its file passed alone (6 tests). The API document service and file lists passed the full suite on
  2026-12-26 (4,220 passed, none failed or skipped). After the grouped document checklist,
  invoice packet history and tour refresh, the full suite passed **all 4,207 tests in 26 groups** with `--workers 3`
  in 8 min 30 s, none skipped.
  The 0.4.5 release suite passed **all 4,204 tests in 25 groups**
  with `--workers 3` in 9 min 25 s, none skipped. A separate run passed 20 API tests on a
  disposable PostgreSQL 17 cluster prepared with all 33 server schema steps, including
  concurrent PO and invoice saves, Finance scenarios, planning, shop progress and accounts.
  The full suite for the shared columns, inspection editor and
  troubleshooting changes passed **all 4,204 tests in 26 groups** with `--workers 3`
  in 8 min 35 s, none skipped. The first run with six workers passed 4,202; the Tk calendar
  keyboard test failed in the light theme and the Qt document folder refresh timed out.
  Both files passed together (71 tests) before the full rerun. No test changes were needed.
  Earlier on 2026-12-24 the full parallel suite passed **4,121 of 4,124 tests
  in 26 groups**. The Tk calendar keyboard test failed for both themes and the Qt document
  folder relocation test timed out. Both files passed on a sequential rerun (71 tests).
  After the Qt Server Accounts window (2026-12-23 evening), the full
  parallel suite passed **4,107 of 4,108 tests in 26 groups**; the one failure was the known Tk
  calendar arrow-key test, whose file then passed alone (65). After the Linux server install kit and the `erp_api` module move
  (2026-12-23), the full parallel suite passed **4,101 of 4,103 tests in 24 groups** in 5 min 49 s.
  Both failures were the recurring `WinError 5` snapshot-publish failure (see Earlier test-run
  flakiness), in `finance` and `master-schedule`; both files passed on a rerun (50 passed).
  For 0.4.4, after the workspace mover, the Choose Workspace rework and its
  taskbar button (2026-12-23), the full parallel suite passed **4,096 tests in 24 groups** with
  no failures in about 4 minutes. After PO quantity changes, peer sign-in and the server connection
  command (2026-12-23), the full parallel suite passed **4,083 of 4,084 tests in 25 groups** in
  about 4 minutes. The one failure was the Tk keyboard-focus test
  `test_alt_keyboard_shortcuts_navigate`; its file passed alone (8 passed). After server batch D (2026-12-23), the full parallel suite passed
  **4,072 of 4,073 tests in 24 groups** in 5 min 16 s. The one failure was a Job Builder PDF test
  that is timing-sensitive under parallel load (see Earlier test-run flakiness); it passed alone six
  times and with its file. After server batches B and C (2026-12-23), the full parallel suite
  passed **4,064 tests in 25 groups** with no failures in about 4 minutes. After server batch A
  and the server test grouping (2026-12-23), it passed 4,057 of 4,059 tests in 24 groups in 5 min 32 s. The two
  failures were known Tk focus tests (inspection visual-check button, Master Schedule calendar
  switch keys); both passed alone. After the PO chooser customer filter (2026-12-23), the full
  parallel suite passed **4,040 tests in 26 groups** with no failures; after the Qt Employee Registry
  rework (2026-12-22 evening) it passed 4,038. The full parallel suite for
  0.4.3 passed **4,034 of 4,035
  tests in 25 groups**. The one failure was the known inspection visual-check Tk test (its
  No-Go dialog was not ready under parallel load); it passed alone, and the whole
  `inspection-front-end` area then passed (355). The phone certificate-at-saw tests (15) also
  passed on a disposable PostgreSQL 17 cluster. The 0.4.2 run passed **4,017 tests**, after a
  first attempt had two transient Windows `WinError 5` failures while publishing staged
  recovery snapshots in `erp-api` and `master-front-end`.
- **Earlier test-run flakiness:** The 2026-12-21 parallel suite passed **3,979 tests, none
  failed**, in 6 min 18 s; one Qt process alone used to take 17 min. Tk GUI checks that depend
  on real windows (keyboard focus, which widget is under a screen point) occasionally fail in
  parallel runs and pass alone: inspection Ctrl+R (`9` instead of `2`), the inspection
  visual-check button (`Accept` instead of `GO`) and the certificate list click test. On
  2026-12-22 the same suite on tag `v0.4.1` passed 3,978 of 3,979; the Master Schedule calendar
  switch's arrow-key test failed the same way and passed alone. Tk is frozen, so these are noted,
  not chased. Earlier failures listed here (inspection-image layout, package count with an
  untracked prototype, Quality Builder version literal, Quote Builder layout) did not recur.
  In `erp-api`, `test_local_api_only_reads_the_saw_certificate_link_for_quality_builder` fails
  about one run in five on Windows with "Could not reach the Open ERP API": its POSTs to routes
  the local API does not have are answered 404 before their bodies are read, and Windows resets
  the connection. It passes on a rerun. Follow-up: send those requests without a body (batch D's
  own unserved-route test does). In `master-qt`, Job Builder's
  `test_pdf_rechecks_after_replacement_prompt_and_blocks_out_of_sync_output` once found no traveler
  PDF under parallel load (2026-12-23); the click likely landed while Generate PDF was still
  disabled. It passes alone. The `WinError 5` snapshot-publish failure keeps recurring: in
  `master-front-end` (`test_recovery.py`) and, on 2026-12-23, in `finance` (`test_recovery.py`) and
  `master-schedule` (`test_capacity.py`), in 4 of the 18 runs kept on the development PC. Each
  passed on a rerun. Windows refused to rename a new snapshot's `.staging-` folder, probably
  because another program (such as antivirus) still had one of its new files open. Follow-up:
  retry that rename briefly in `publish_snapshot` (`qms_common/database.py`) before failing; a
  shop PC could hit it too, and the snapshot then stops with an error instead of saving.
  On 2026-12-25 (documentation-only change, shop PC), a slow full parallel run of 4,207 tests in
  28 groups had two failures. The `erp-api-2` worker printed a Windows access violation inside
  `socket.create_connection` during `test_local_server.py::test_unreachable_local_api_names_the_cause`
  (which still passed), then ended without a summary during
  `test_shutdown_drains_slow_request_before_switching_databases`, leaving 24 tests unrun. Quality
  Builder's `test_material_library_picker_and_rescan_only_replace_confirmed_snapshot` hit its
  10-second wait while its group took 12 minutes. Both passed on a rerun: the whole `erp-api`
  folder (158) and the Quality Builder file (68). Watch for the access violation again.
- **Test isolation fixes (2026-12-21):** The self-test now clears its API routing and restores
  Metrology's database selection. The root `conftest.py` restores Metrology's selection after every test.
  Certificate saves and new POs now get strictly increasing timestamps
  (`qms_common.database.stamp_after`), so same-tick saves keep stale checks and newest-order
  sorting correct. The live dashboard retries while the open page is reading its snapshot.
- Latest tester release: **[0.5.3](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.5.3)**,
  with the administration workspaces, orphan recovery, pre-login desktop checks and optional
  Linux update helper. [Release notes](./packaging/README.md#version-053). Publishing does
  not install either the desktop or the server.
- Previous tester release: **[0.5.2](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.5.2)**,
  a bug fix: on the training server's Prometheus the 0.5.1 network errors query was refused,
  which left Load, Network and Alerts "Unavailable". 0.5.2 sums received and sent errors
  separately and fixes the NetworkErrors alert rule the same way; a refused temperature, network
  or uptime reading now just leaves that reading out. Servers on 0.5.1 should update and re-copy
  the alert rules. [Release notes](./packaging/README.md#version-052). Publishing
  the Windows installer does not update the training server.
- Previous tester release: **[0.5.1](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.5.1)**,
  from `17daca0` (2026-12-31), with CPU temperature, network and uptime in Server Health and
  its Alerts and Connected devices drawers. API contract 2 is unchanged.
- Earlier tester release: **[0.5.0](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.5.0)**,
  from `d037795` (2026-12-31), with standard, editable roles and Server Health (API contract 2).
- Previous tester release: **[0.4.10](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.4.10)**,
  from `344913b` (2026-12-30), tagged `v0.4.10` here, with separate Administration and
  IT & Systems groups and IT-only sign-in.
- Previous tester release: **[0.4.9](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.4.9)**,
  published as the standard Latest on 2026-12-30 from `ad1de2e`, tagged `v0.4.9` here.
  Built on the programming PC with pinned Python 3.14.7 and libraries (1,052 program files).
  The packaged self-test opened 18 modules. With a private profile, Qt opened the workspace
  chooser and logged version 0.4.9. The Latest endpoint returned `v0.4.9`. GitHub's SHA-256
  digests for Setup, the source zip, `OpenERP-contract-1.txt` and `SHA256SUMS.txt` matched
  the local files; the downloaded installer also matched. The owner confirmed sign-in
  from an updated desktop. A mismatched client and server have not yet been tried.
- Previous tester release: **[0.4.8](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.4.8)**,
  published as the standard Latest on 2026-12-28 (local time) from `c6438d8`, tagged `v0.4.8`
  here. It adds connection codes. Built on the owner's programming PC with Python 3.12.10, so
  the program folder has 1,976 files instead of 0.4.7's 1,052, mostly `_internal\_tcl_data` and
  `_internal\tzdata`. The packaged legacy self-test opened 18 modules. The Qt executable started
  with a private profile (which needs its own `USERPROFILE` too, or the example workspace opens
  from the real Documents folder) and showed "Open ERP 0.4.8". Its **Connection Code...**
  passed all four steps against the training server over Tailscale and saved a certificate whose
  SHA-256 matched the code (no sign-in). The anonymous Latest endpoint and the app's own checker
  returned `v0.4.8`; Setup, the source zip and `SHA256SUMS.txt`, downloaded anonymously, matched
  the local files. On the programming PC an installed 0.4.1 updated to 0.4.7, whose **Help >
  Check for Updates...** verified 0.4.8's size and SHA-256, installed it in place and confirmed it
  on restart. All 1,976 installed program files matched the build. The simulator, real gauges
  and a PC in the shop remain to be tested.
- Previous tester release: **[0.4.7](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.4.7)**,
  published as the standard Latest on 2026-12-27 (local time) from `82eca89`, tagged `v0.4.7`
  here. Both 0.4.6 and 0.4.7 update checkers found it after the public feed refreshed. The
  0.4.6 downloader verified Setup anonymously. The public source zip and `SHA256SUMS.txt`
  matched the local files. All 1,052 application files matched the installer payload.
  The packaged legacy self-test opened 18 modules. The Qt executable started with a private
  profile and created its example database. Eight checks using the bundled code passed,
  including part navigation, drawer layout, card movement and Undo. The isolated simulator
  installed, opened setup and returned 1.25 mm. Setup was not run over the dev PC's 0.4.6
  installation; on 2026-12-28 the programming PC's installed 0.4.1 updated to it in place.
- Earlier tester release: **[0.4.6](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.4.6)**,
  published as the standard Latest on 2026-12-26 (local time) from `613acf8`, tagged `v0.4.6`
  here. It adds the API's stored-file lists (Part Builder drawings, PO customer documents, job
  documents and employee files) and grouped document packets. The anonymous Latest endpoint
  and the app's own checker returned `v0.4.6` (installable, checksum found). Setup, the source
  zip and `SHA256SUMS.txt` were downloaded anonymously and matched the local files. The packaged
  legacy self-test passed all 18 modules. Setup installed 0.4.6 on the dev PC and the packaged
  app started; the owner approved it before publishing. A packaged upgrade from 0.4.5 and the
  file lists from an installed client remain to be checked on the shop PC.
  **0.4.5**, **0.4.4**, **0.4.3**, **0.4.2** and **0.4.1** remain
  available; **0.4.0** stays a manual-download pre-release; **0.3.0** (2026-12-16, Tk) is the
  rollback. The version lives in
  `packages/master-front-end/src/master_front_end/__init__.py`.
  This repository's first commit has
  the same program code as 0.2.16; only documentation, test example names, an example spreadsheet
  and the README setup steps were cleaned up.
- **Guided Tour refresh (in progress):** 21 Qt pages across Getting Started, Job Pipeline,
  Quality Builder, Invoice Builder, Schedule (By Job and By PO), Blankets and Shop Board.
  The remaining 28 pages and tester checklist
  are marked Legacy Tk. The Qt generator uses an offscreen window and disposable example workspace;
  the old Tk capture builder requires `--legacy`. Do not describe this as a complete tour cutover.
- **0.3.0 milestone:** The loopback API is now the default in source runs and installed builds
  (`OPEN_ERP_API=0` falls back to direct database access). It handles
  Part Builder part reads/writes, lifecycle status, safe deletion and operation rates; Master
  Schedule rows, comments, status edits, payments, closing and reopening lines, and the Quotes
  tab/calendar follow-up workflow; Contact
  Registry and the Sales customer list; Employee Registry (with a "changed by someone else" save prompt) and Time Tracker
  sessions; core PO Builder workflows; Job Builder PO review, component previews, build
  relinking and transactional traveler saves; Shop Board reads, route review, production progress,
  history, work-center setup and machine capacity; and core Invoicing reads,
  writes, payments and historical Quote/Part pricing lookups. PO Builder Part Builder lookups
  and exact Quote line-price lookups also use the API. Quote Builder quote reads/writes,
  stale-edit checks, pricing lookups, rounding/PDF settings and follow-up records use the API.
  Metrology inventory, asset-tag settings, shared lookup lists and calibration history now use
  the API through the remote Metrology store; the Metrology schema and tag operations support
  PostgreSQL. Qt now downloads calibration PDFs through the file API.
  Material Planner saved plans, remembered materials, PO imports and certificate lookups now use
  the API through remote stores. Its remembered-material schema and queries support PostgreSQL;
  cut-sheet PDFs remain local.
  Tooling Library catalog items, assemblies, type/series settings, Fusion imports and reusable
  churn profiles now use the API through `RemoteToolingStore`; Part Builder's profile picker uses
  the same API store and supplier choices use the API-backed Contact Registry. Fusion files and
  build-sheet PDFs remain local. The Tooling Library's NOCASE schema/query paths now use
  PostgreSQL-compatible indexes and `LOWER()` queries; its PostgreSQL end-to-end round-trip still
  needs validation.
  Crystal Ball part history, stock, yearly history, pricing analysis and revision usage now use
  `RemoteCrystalBallStore` in API mode. Combine / Set Revision snapshots on the API host and applies
  its cross-module rewrites atomically; PostgreSQL execution still needs live validation. The
  API files pricing reports and draws stock labels (ADR 0029 phase 4); the
  desktop keeps copies in Downloads. The focused Crystal Ball/API/shell coverage
  passed **170 tests**.
  Expense Tracker entry and overview use `RemoteExpenseStore` in API mode for purchases, bills,
  supplier credits, and supplier/category reference data. Qt uploads receipts and credit
  memos through the file API; CSV exports stay on the desktop.
  All six Finance tabs now switch together in API mode: reports, planning scenarios, tax
  mappings, bank reconciliation and General Ledger (journals, reversals, source postings,
  opening balances and period close/reopen). The API host stores bank originals and Qt bank
  evidence. Qt exports reports locally with verified copies of linked files. Standalone Finance still
  uses its configured database directly. Finance HTTP and desktop coverage passed on SQLite and
  a disposable PostgreSQL 17 instance.
  Part deletion now rechecks database and inspection-folder references and takes a pre-delete
  recovery snapshot through the API. PDFs, follow-up notes and other document-folder work remain
  local. The default SQLite workflow is unchanged.
  PostgreSQL PO deletion requires a successful recovery snapshot, and PostgreSQL `real`
  columns widen to `DOUBLE PRECISION` to match SQLite's floating-point precision.
  Invoice read/write and payment flows and a PO backup/restore drill were verified with
  disposable PostgreSQL training data. The sent-quote query now uses portable SQL, preserving
  distinct parts in quote-line order. The previous full API run against disposable PostgreSQL 17
  had 48 passes and one unrelated Sales screen failure when it tried to open a local database
  path. An isolated Metrology inventory/calibration API round-trip also passed on PostgreSQL.
  Material Certificate registry registration, lookup and updates also pass on PostgreSQL, including
  concurrent PDF deduplication and the v3→v4 upgrade that drops the old unique PDF constraints so
  separate material lines can share one PDF. Isolated Metrology and Material Planner API
  round-trips also pass on PostgreSQL. The Tooling Library API round-trip was verified on SQLite;
  PostgreSQL tooling validation was not run because no local PostgreSQL server tools were available.
  Tooling Library: 106 focused tests passed; Part Builder tooling churn: 10 passed; API round-trip
  and shell API-wiring tests: 1 passed each.
  Users & Permissions now indexes role names with `LOWER(name)` on PostgreSQL (SQLite keeps
  `COLLATE NOCASE`) and saves under the write lock; its local-API routes passed a round trip on a
  disposable PostgreSQL 17 cluster.
  On PostgreSQL, driver errors escaping `open_connection` stay
  `sqlite3.Error` rather than becoming `DatabaseError`, so some screens' error handling misses them.
  Local SQLite file selection, legacy employee-number sign-in and Tk's Users & Permissions still
  use direct access (Qt's Users & Permissions uses the local API). Phases 1 (local workspaces)
  and 2 (identity and setup) now have stable
  workspace IDs, a copy action, and a private HTTPS server setup pilot. The server pilot uses
  its own user accounts and revocable sessions. The first Phase 3 slice provides role-gated
  Schedule, Calendar, and Board views; server accounts get the built-in Shop Floor, Office,
  or Admin role from the trusted host. Other business routes and modules remain closed, except the
  phone certificate-at-saw routes (traveler lookup, certificate lookup, audited attach) that any
  business role can use; Quality Builder reads that link and fills Scan Material Tag with it.
  See the
  [workspace and access roadmap](./docs/workspace-and-access-roadmap.md) and
  [API pilot](./packages/erp-api/README.md#start-a-private-https-setup-pilot).
  Phase 4 has server-workspace idle/manual locking, user switching, and periodic session/role
  revalidation, administrator session listing/revocation, and audit history. Enabled Schedule,
  Board, company-profile, and SQLite backup-policy writes commit with their audit entries.
  Manual API backups are staged and withdrawn if their audit commit fails. Audit additional
  business actions as their server routes are enabled.
  Shop Board's focused SQLite tests and API/shell wiring pass; a disposable PostgreSQL API
  round trip also passed for snapshot, proposal, review, advance, stale-action rejection and
  machine capacity. Shop-floor document files remain local to the desktop.
  Full SQLite suite after the Quotes follow-up migration: **3,443 passed, 6 failed** (five known
  Windows Tk menu failures and one intermittent Finance calendar test that passed on rerun).
  Version 0.3.0 was released to testers on 2026-12-16 with the API on by default.
- Tags `v0.2.0` to `v0.2.16` belong to the earlier history; their source zips are on the Downloads
  releases. Version 0.2.17 is the first release tagged here.
- Version 0.2.23 adds the Finance cash-basis General Ledger (postings preview, manual journals,
  reversals, payables, opening balances, month close) and reconciliation payee hints; blanket
  closeout jobs/travelers; inspection resume and search-popup fixes; Time Tracker week numbers
  (Excel WEEKNUM, Sunday start); Sunday-first shared date picker everywhere (PO/Quote Builder
  private copies removed) plus an Inspection Date picker; and the synced-copy guard
  (`qms_common/sync_guard.py`, `master_front_end/sync_guard_dialog.py`): a save stamp in
  `suite_metadata` / `<db>.open-erp-stamp.json` / snapshot manifests blocks opening an
  out-of-date Drive copy (Retry / Exit / Open Anyway after typing OPEN), and
  `<db>.open-erp-in-use.json` warns when another PC has it open. Restoring an older backup over
  the live file will trigger the block; choose Open Anyway to adopt it.
- Version 0.2.22 adds Crystal Ball Pricing with current/proposed profit and margin,
  traveler-order cost details, CPI planning, yearly price-minus-cost chart and PDF/JSON
  snapshots. Quote Builder gains tier margins, Enter-to-add and multi-line removal;
  Database > Margin Colors... sets shop-wide thresholds (Admin). Pricing prefers active
  builds over obsolete duplicates; folder rename offers skip occupied destinations.
  No schema migration; margin limits live in `suite_metadata`. The user guide and tour
  cover Pricing, the shared limits and Quote Builder changes.
- Version 0.2.21 adds **Close Blanket...** on Master Schedule's Blankets tab: one closeout
  invoice per blanket PO bills the unreleased remainder at the blanket line price
  (`master_schedule/blanket_closeout.py`; invoicing schema v6 table `blanket_closeout_rows`).
  Closed-out blankets have no remainder in Master Schedule, Finance, PO Builder or the Agent
  API. Shop Board **Finish through** became a click-to-pick list of remaining operations.
  Every PC sharing a database must run 0.2.21 before a blanket is closed out.
- Version 0.2.20 adds the opt-in local Agent API and a per-PC assistant launcher, for
  training databases only. Queries cover production, routing, contacts, timestamps and
  nonfinancial Crystal Ball data; UI requests open records or stage reviewed step edits.
  Weekly Material Planner additions save directly after chat approval. Modal editors defer
  queued actions; legacy blanket balances are excluded and ordered-together searches have
  bounded work. No database schema change. The assistant is separately installed, not bundled.
- Version 0.2.19 adds Part Builder **Save As...** (right-click Save): copies the open build,
  including unsaved edits, to a new Active part/revision; drawings optional and off by default.
  No database change.
- Version 0.2.18 fills a blanket release line's PO Builder unit price from its parent blanket
  (saved line price, else the blanket-quantity quote, else the release-quantity quote). No
  database change.
- Version 0.2.17 includes the multi-line PO To Do repair, quote-follow-up calendar and pill
  switch, rolling fictional example dates and expanded examples, cropped company window
  icons, and Part Builder stale-edit checks. PostgreSQL connections/credentials/adapters
  are groundwork only: SQLite is still the supported production backend, with no server
  picker or verified migration. Bundled dependency extras now receive licence notices.
- Full suite on 2026-12-14 (3,380 collected): **3,373 passed, 7 failed**. Five Windows Tk
  menu-index tests failed with `unknown option "-label"` / `"-menu"`; these are the same
  platform-specific failures recorded in earlier runs. The intermittent Finance calendar
  account-selection test failed in the full run and passed in an isolated rerun. The
  third-party-notice package-count test was updated because the API pilot adds
  `open-erp-api` to the bundled suite; all six notice tests pass in a targeted rerun.
  Existing dependency deprecation warnings and Tcl teardown callback messages remain.
- Three Crystal Ball GUI tests (`test_forecasting_gui.py`, `test_ranking_trend.py`) fail if
  job-traveler's tests run first in the same process; the normal full-suite order passes.
- Intermittent, not yet explained: `material-certificates/tests/test_labels.py::
  test_label_prints_supported_unicode_punctuation_without_changing_saved_fields[material_tag]`
  failed once in a full run (zxing-cpp read 2 barcodes instead of 1). It passed in another full run,
  in 15 reruns on their own and with 400 random certificate IDs. The label reads the company
  profile from whatever database is configured, so earlier tests may affect it.

## Changes merged from the other PC for 0.2.23

- Blanket closeouts now atomically create the final invoice and jobs/travelers for only the
  billed remainder, including assembly components. Inspection preparation follows in the
  suite; file/setup failures keep the saved invoice/jobs and retry through Update Traveler.
  Invoice Builder adds permission-gated Open Closeout Job. Historical closeouts can explicitly
  create missing travelers and repair exact part-build links without another invoice or release.
  Original PO-line identities and commitment quantities stay intact. No new schema migration.
- Final Inspection resumes saved progress instead of reusing Part ID 001 after restart.
  Suite and standalone normal-close guards settle pending writes; a failed write offers Retry
  or Cancel to keep the window/results open. In Process remains deliberately transient.
- Shared type-ahead popups use their owner's monitor work area, follow window/layout changes
  and dismiss when hidden. Negative monitor coordinates no longer force them onto the primary.
- The user guide, related READMEs and guided tour cover these workflows. They shipped in 0.2.23.
- Pre-commit validation exercised all **3,342 tests** in 22 isolated package/root groups after
  the single-process run stopped with `Tcl_AsyncDelete` in the workbook writer thread.
  The isolated run had 3,332 passes and 10 failures. After installing the documented missing
  PyInstaller build dependency, five failed checks passed on targeted rerun (notices, the
  update-clock assertion, two newest-quote checks and quote-button layout). The five previously
  documented Windows Tk menu-index failures remain. No tests were skipped. The rebuilt
  48-page tour, including the closeout-job page, passed its screenshot/content checks;
  seven existing Finance/AP controls still have no tour description.

## Open work

- [ ] **Move the real data to the server (owner plan, 2026-12-28).** The shop uses all nine
  ADR 0029 phase 4 areas most weeks, so all of phase 4 comes before the move; the guard rails
  stay (version check, "not on the server yet" messages). Order: (1) phase 4 **done**:
  Save As drawing copies, Folder Cleanup, Crystal Ball reports, record-folder moves,
  calibration PDF viewing and Sales passed their API tests on PostgreSQL (2026-12-30);
  (2) desktop retirement, Sales transfer and paired local backups built and tested on copies
  only; still need full recovery away from the server and independent copies (cutover step 7);
  (3) [Owner Export](./docs/postgresql-server.md#owner-export) back to SQLite and ordinary
  files built; verify the complete tree and business totals during rehearsal; (4) the version
  check (item 11 below); (5) 0.4.9 published and training server updated 2026-12-30;
  one updated desktop signed in successfully; (6) fresh training import **activated**:
  trial rolled back, then the retained import verified every copied value. Source
  file hashes and directories, legacy Sales files, record folder tags and certificate
  hashes matched with no link warnings. Desktop sign-in and Backup Status passed.
  The Trial Balance matched the single-user save. Separately, **P&L Overview** using
  **Invoice Date** and the receivables totals matched to the cent. The Master Schedule
  summary matched too. Compare the same report on both systems: Master Schedule
  includes future-dated unpaid invoices that Finance excludes at the report date.
  Shop Board column counts and visible in-process card locations matched. Not every
  finished card was visible. **Open Traveler** opened the expected saved PDF.
  Other document workflows, Owner Export and recovery remain open;
  (7) cutover day requires a new snapshot of the then-current single-user workspace.
- [x] **Material Recall rebuild on the training server (2026-12-30).** The first trial
  had only the document root marker and read no job workbooks. After the refresh,
  **Rebuild Index** on the 0.4.9 desktop matched the pre-switch workbook and
  certificate counts with no shared-PDF, unmatched-PDF or unreadable warnings.
- [x] **Material Recall for an existing training job (2026-12-30).** The operator
  opened the certificate PDF, found a familiar job and confirmed that **Open in
  Quality Builder** showed the expected workbook and recorded measurements.
- [x] **Material Recall for a new training job (2026-12-30).** The operator followed
  the newly attached certificate back to the inspection in Quality Builder before
  rebuilding and reported the follow-up check passed. No second rebuild counts
  were recorded. Export is out of scope for now.
- [x] **Pin the build tools (owner decision, 2026-12-28).** Setup bundles the Python and
  libraries of the PC that builds it. 0.4.1 to 0.4.7 were built on the dev PC with Python 3.14.7
  and 0.4.8 on the programming PC with 3.12.10, and no library versions were pinned.
  **Done (2026-12-30, development only):** [.python-version](./.python-version) pins Python
  3.14.7 and [constraints.txt](./constraints.txt) the exact version of each of the 54 libraries
  installed from PyPI (the programming PC's versions, less an unused `pyserial`). The root
  README setup installs with them; `packaging\build.ps1` stops on any difference
  (`packaging\check_build_pins.py`) and `tests\test_build_pins.py` fails on one. The
  programming PC now has Python 3.14.7 from python.org (installed for the user, PATH and the
  `py` launcher unchanged) and a new `.venv` built from the pins. The old 3.12.10 environment
  backup was removed after the suite passed. **Still to do:** on the
  dev PC, pull and run `.\.venv\Scripts\python.exe packaging\check_build_pins.py`; its Python
  is already 3.14.7, so `pip install -r constraints.txt` (and uninstalling anything not
  pinned) should be all it needs.
- [x] **Trust the shop server's certificate on the other PCs (step 9C, 2026-12-25).**
  **Done (2026-12-26):** the second PC also trusts the shop certificate authority and connects
  to the server from the **Private Server** tab; no Open ERP or API changes were needed. Its
  two tips are now in the guide's step 9 and Troubleshooting: type the whole word `yes` at
  `scp`'s first question, and run `certutil` in a window whose title starts with
  **Administrator:** (otherwise `0x80070005`). The shop
  server now runs a **training copy** of the workspace at `https://192.168.68.73:8443` (all 15
  steps of the [Linux guide](./docs/linux-server-install.md) done on 2026-12-25; the live
  workspace is still the Google Drive SQLite file). For any further PC, use **Private Server >
  Connection Code...** (the server has it since 2026-12-28; a PC needs 0.4.8 or newer, or a
  source run) with
  `open-erp://192.168.68.73:8443?ca-sha256=0a8ae20c4af66264832bb1f3df5485249251a88b227878ce8966f771ed41c50a`
  ([step 13](./docs/linux-server-install.md#13-connect-the-pcs)). The by-hand way still works;
  do this once ([step 9](./docs/linux-server-install.md#trusting-the-certificate-by-hand)):
  1. In PowerShell, copy the certificate and show its fingerprint:

     ```powershell
     cd $HOME\Downloads
     scp you@192.168.68.73:/etc/open-erp/tls/shop-ca.crt .
     certutil -dump shop-ca.crt | Select-String "Cert Hash\(sha256\)"
     ```

     It must read `Cert Hash(sha256): 0a8ae20c4af66264832bb1f3df5485249251a88b227878ce8966f771ed41c50a`.
     If it differs, stop: the file is not the shop's. If nothing prints, run
     `certutil -dump shop-ca.crt` alone and find that line. Re-running `make-certificates.sh`
     keeps this authority, so the fingerprint stays the same until it expires on 2036-12-22.
  2. In PowerShell opened with **Run as administrator**:
     `certutil -addstore -f Root "$HOME\Downloads\shop-ca.crt"`. It should end with
     `CertUtil: -addstore command completed successfully.`
  3. Check it with Open ERP, not a browser: run it at the server's code version (`47d36fc` on
     2026-12-25; there is no server/desktop version check yet), open the **Private Server** tab,
     enter `https://192.168.68.73:8443` and sign in with a server account (step 13). Windows' own
     HTTPS tools (`curl.exe`, `Invoke-WebRequest`) reject the server certificate
     (`HasNotPermittedNameConstraint` on the authority's name constraints; browsers weren't
     tried), while Open ERP's Python client accepts it. The guide now says so; the fix is in the
     server follow-ups below.
  4. Check the [file rollout](./docs/adr/0029-api-serves-document-files.md#rollout) against the
     versions actually installed on **both** the PC and training server. Skip actions not
     migrated in those versions: the training copy can still point at the shop's real document
     folder for them. A test on this work branch is not a training-server update.
- [ ] **Shop server follow-ups (from the first install, 2026-12-25).**
  1. **Windows refuses the server certificate.** `curl.exe` fails with `SEC_E_WRONG_PRINCIPAL`
     and .NET reports `HasNotPermittedNameConstraint` on the shop authority, while OpenSSL and
     Python accept the same certificate. Suspected cause, not confirmed: Windows checks the
     server certificate's subject name (`CN=Open ERP server`) against the authority's name
     constraints (private address ranges plus `DNS:invalid`, in
     [make-certificates.sh](./packaging/linux/make-certificates.sh)). A throwaway authority that
     Windows didn't trust didn't reproduce it, so test with a trusted throwaway authority on a
     spare PC. Candidate fix: no subject name, address in the alternative names only.
     Re-issuing only the server certificate keeps the authority and its fingerprint, so the PCs
     need nothing new. Keep `tests/test_linux_server_kit.py` passing.
  2. **Empty document folder for a workspace that has one.** `erp_api.server_pilot` calls
     `locate_root_manually` without marking when the workspace already has a document root, so
     an empty server folder fails with "is not marked as an Open ERP document folder". Guide
     step 8 now copies just the marker for a trial; consider an explicit option instead.
  3. **First administrator without an employee.** `auth_admin` creates the setup administrator
     with no employee link, so records show the username. Guide step 7 now adds `--employee`;
     consider asking for the employee number when creating the first administrator.
- [ ] **Connection wizard for new PCs and remote employees (planned 2026-12-26).** Trusting the
  shop server on a PC (step 9C above) takes `scp` with a Linux login, a by-eye fingerprint check
  and an administrator window. Replace it with "paste a connection code, then sign in".
  **Phase 1 built (2026-12-28)** and worked against the shop's server over Tailscale the same
  day; see Current state. Leave this open until a PC in the shop has used a code too.
  **Decided (2026-12-26):**
  - **Open ERP keeps its own copy of each server's certificate authority**, saved with the
    server profile (beside `server-workspaces.json`), not in the Windows trusted list: no
    administrator, no Windows pop-up, other programs unaffected, and the same approach suits
    Android, whose apps ignore user-added certificates by default. PCs that already trust the
    shop authority through Windows keep working.
  - **An administrator's connection code** carries the server address and the authority's
    SHA-256 fingerprint. The wizard downloads the authority from the server, refuses it unless
    the fingerprint matches the code, saves it, then signs in. The code isn't secret but must
    come from the administrator (text or email); it stays the same for every PC until the
    authority expires (2036-12-22).
  - **Invites** (the person sets their own password from a one-time code) wait for a later phase.

  **Phases:** (1) Shop network: the saved per-server authority, **Server Accounts > Connection
  Code...**, the wizard on the Private Server tab with step-by-step checks that say what failed
  (can't reach the server, certificate doesn't match the code; a different workspace and a
  wrong password show at the normal sign-in that follows), and a server route that hands out
  its authority (`server.pem` holds only the server certificate, which is why step 9C uses
  `scp`). Built 2026-12-28. (2) Remote employees over Tailscale. Since
  2026-12-27 the server offers its shop address over Tailscale
  ([guide](./docs/linux-server-install.md#working-from-outside-the-shop-tailscale)), so remote
  PCs use the same address and the code needs only that one; the wizard says when Tailscale
  may not be running. It worked on 2026-12-28 with nothing more to build. A second server
  address (firewall, `OPEN_ERP_BIND_ADDRESS`, `OPEN_ERP_PILOT_HOST` and the certificate; see
  [Known limits](./docs/linux-server-install.md#known-limits)) is no longer needed for it. (3) Invites.

  **Answered (2026-12-28):** the code is text to paste (`open-erp://<address>:<port>?ca-sha256=<fingerprint>`;
  a QR code for phones can carry the same text later), and the server hands out its authority
  through a route open before sign-in. The Agent API's one-time pairing code stays the
  precedent for invites.
- [ ] **Server status for administrators, plus Cockpit (planned 2026-12-26).** Today, checking
  whether last night's backup worked, how much disk is left or when the certificate expires takes
  SSH (`journalctl -u open-erp-backup`, `df -h`, `openssl x509 -enddate`). **Decided (2026-12-26):**
  - **Cockpit for the machine:** CPU, memory, disk, services (restart `open-erp-api`), logs and
    Ubuntu updates in a browser at `https://<server>:9090`, signed in with the Linux login. Add it
    to the [Linux guide](./docs/linux-server-install.md) as an optional step. Open port 9090 only
    to the shop range, like 8443 in step 11. Cockpit's own certificate is self-signed, so the
    browser warns until it gets one from the shop authority (after follow-up 1 above).
  - **A window in Open ERP for the business side:** **Database > Server Status...**, beside
    Server Accounts in [shell.py](./packages/master-qt/src/master_qt/shell.py), for the Admin role.
    It refreshes every 30 seconds while open and says OK / needs a look / problem in words, not
    only colors. Not a web page served by the API (a browser sign-in would be a new door to
    protect) and not a Cockpit add-on (JavaScript, and a Linux login instead of an Open ERP one).

  **Partial:** backup results and Retry have their own setup-administrator-only window.
  **Phase 1 built (2026-12-31):** **IT & Systems > Server Health...** (not Database > Server
  Status) with service, database, backups, Prometheus load and alerts, disk space, certificates
  (checked over HTTPS as a desktop does, so `api.env` needs no certificate path) and Connected
  Devices with sign-out ([ADR 0031](./docs/adr/0031-replaceable-monitoring-provider.md)).
  Still open: database size, standalone dump list, failed sign-ins and recent errors (phase 2),
  trends (phase 3), Cockpit, and a training-server rehearsal of the Prometheus steps.

  **What it shows:** API running and its version (`/health`); database type (`/v1/workspace`) and
  size; the last verified nightly job per destination, including failures and missed runs
  (a new `open-erp-*.dump` alone could be a PO snapshot or an incomplete paired job).
  Also show standalone dump time and size (on PostgreSQL the API can take a backup but not
  list them, see [maintenance.py](./packages/erp-api/src/erp_api/maintenance.py)); free space for
  the backup and document folders (warning below 10%); when the server certificate expires
  (2029-03-30 for the one made at install; 825 days each time it's renewed; warning 60 days ahead)
  and when the shop authority does (2036-12-22); how many people are signed in (as in Server
  Accounts > Signed In Now); failed sign-ins; errors in the last 24 hours.

  **Phases:** (1) One admin-only route that returns a snapshot of what the API can read itself
  (version, database, backups, disk, certificates, sessions), and the Qt window. The certificate
  path reaches Uvicorn on its command line in `open-erp-api.service`, not the app, so the route
  needs it in `api.env`. (2) Record failed sign-ins (today only short-lived rate-limit counts in
  `erp_login_attempts`, see `sign_in` in
  [accounts.py](./packages/erp-api/src/erp_api/accounts.py)) and keep recent API errors (today only
  in `journalctl -u open-erp-api`). (3) Maybe charts over time (sign-ins, requests per day).
- [ ] **Next: move the shop workspace to the PostgreSQL server, database and documents.** The
  server hardware has arrived; the owner plans to move off the Google Drive SQLite workspace within
  a few weeks. Write the plan into [postgresql-server.md section 6](./docs/postgresql-server.md#6-migrating-an-existing-sqlite-database)
  and roadmap item 5, then build it and rehearse it on a scratch database and folder on the server.
  SQLite stays the production database until cutover day. **Remote access first (2026-12-27):**
  the owner works away from the shop most days, so Open ERP must work over Tailscale from
  outside the shop before cutover. A remote tester's PC signs in that way since 2026-12-27, and
  the owner's programming PC since 2026-12-28 (added with a connection code); phones haven't
  been tried yet.
  1. **One true copy.** Close Open ERP on every PC, let Drive finish syncing, then compare the
     save stamps and recent snapshots. The tool refuses a copy that `sync_guard.check_stale`
     flags. On 2026-12-23 an out-of-date copy had overwritten about two days of shop-PC work
     (board moves, two Part Build edits, an expense); it was restored selectively from a recovery
     snapshot after a rehearsal on a copy. Expect more of this until the move.
  2. **Database copy tool, run on the server.** Target an empty PostgreSQL database only. Create
     the tables with each module's `ensure_schema`, then copy every table in one transaction,
     keeping IDs, timestamps, version counters and the workspace ID (this is a move). Reset
     identity counters such as `shop_board_events.id`. Building blocks: the recovery JSON exports
     and `erp_api.recovery.restore_database_from_exports`, which only writes SQLite today.
     **Decided (2026-12-23):** a toolkit-neutral engine plus a server command now
     (`check` = full copy, checks and report, then roll back; `move` = re-runs every check, then
     commits), a Qt wizard later; only into an empty database or a fresh setup with no sign-ins
     and no records, so migrate before creating server accounts; database first, documents as a
     later step; a desktop command then marks the Drive database retired (read-only).
     **Probe (2026-12-23, copy of the 2026-12-21 snapshot on a throwaway PostgreSQL 17):** all
     22,909 rows in 103 tables copied in 3 s with no rejected or changed values and no broken
     links, as the ordinary database owner. Findings for the tool: `material_planner`,
     `tooling_library` and `tooling_library.churn_schema` pick their SQL with
     `database_backend()` (the saved default) instead of the connection, so they fail on
     PostgreSQL while SQLite is the default; fix them first. Re-create the legacy
     `historical_import_batches` table and `material_plans.customer_id` column as recovery does.
     Setup seeds a new workspace ID and default lists, so empty every table before copying.
     The ledger guards refuse lines added to a posted entry; the snapshot's ledger is empty, but a
     run showed the table owner can pause user triggers (`ALTER TABLE ... DISABLE TRIGGER USER`,
     link checks stay on) inside the copy transaction and re-enable them. Copy parents before
     children, including within `gl_accounts`, `gl_journal_entries` and `purchase_orders`.
     **Built (2026-12-23):** the engine `qms_common.workspace_move.move_workspace` and the server
     command `python -m erp_api.server_migration check|move <file>` (uses the saved server
     connection; see [postgresql-server.md section 6](./docs/postgresql-server.md#6-migrating-an-existing-sqlite-database)).
     It refuses a damaged, out-of-date or still-open source and any target holding records or
     accounts, brings a private copy up to this version, copies parents first, compares every
     value, resets counters and re-runs setup. The three `database_backend()` modules now ask the
     connection. A live run on PostgreSQL 17.12 with the 2026-12-21 snapshot moved 22,965
     records in 104 tables in 2.8 s; a second move was refused. Found live: the deferred
     `purchase_orders.blanket_order_id` link needs `SET CONSTRAINTS ALL IMMEDIATE` before the
     guards are paused, and seeding roles imported Tk (fixed with `module_catalog`). Not yet
     done: document-tree transfer and verification (step 4) and a Qt wizard. Retirement and
     Sales transfer are separate commands (steps 5 and 6).
     **Shop server (2026-12-25):** `check` and `move` ran on the real server with a training
     copy: 22,806 records in 104 tables.
  3. **Verify the data.** Compare row counts and content per table and check foreign keys. Compare
     totals the app shows (open PO value, invoice totals, trial balance, board positions), then
     open the workspace in the app.
  4. **Copy the documents.** The database already sits inside the document root, so the server
     gets the same tree: the whole root, with its hidden `.open-erp-root` marker and folder tags,
     goes in the server's document folder, which the API serves to the PCs
     ([ADR 0029](./docs/adr/0029-api-serves-document-files.md)). Mark the Drive folder "Available
     offline" and pre-copy a week ahead; copy only new and changed files on cutover day. Verify
     each file's SHA-256, that every record link in the migrated database resolves, and that
     certificate PDFs match their stored hashes. The root ID travels with the database and the
     marker; register the folder with `python -m erp_api.server_pilot --document-folder <folder>`.
     All links are root-relative except imported quote history's `source_file`, which is shown
     as text only; leave it. The [Linux guide's step 8](./docs/linux-server-install.md#8-copy-the-document-folder)
     copies and registers the folder on the server.
  5. **Retire the Drive copies (built, not run on real data).** Follow the
     [production-only instructions](./docs/postgresql-server.md#retire-the-original-desktop-copy).
     `retire` archives SQLite without changing its bytes, blocks the original path and
     disables the old document marker. Check every PC has synced, make the old tree
     read-only and use Private Server. This is not a backup of future server work.
  6. **Sales transfer (built, run during step 4 before retirement).** Qt uses `Sales` at the
     top of the document root. Run [copy-sales](./docs/postgresql-server.md#copy-legacy-sales-files)
     on the copied SQLite file beside the old `Sales` folder. Compare with the original PC's
     inventory and test the saved notes, projects and a renamed customer. Keep SQLite backups
     with the old file; finish or discard drafts before cutover (PostgreSQL drafts are per user
     on each PC).
  7. **Back up together before cutover.** The existing 02:30 timer remains database-only
     unless the [local Restic drop-in](./docs/linux-server-install.md#optional-local-restic-backup)
     is installed. `qms_common.workspace_backup.BackupProvider` is the replaceable interface.
     The job checks the selected PostgreSQL connection and active registered root, pauses a
     running API for one dump and file snapshot, then resumes before verifying a scratch
     restore. Only verified snapshots enter scoped retention. Run the integration test by
     setting `OPEN_ERP_TEST_RESTIC` to a verified executable for `test_workspace_backup.py`.
     [Training results](./docs/linux-server-install.md#optional-local-restic-backup) cover
     the local job, not disaster recovery. Documents and backups currently share a disk.
     Still needed: more unattended runs (the first, 2026-12-30, passed), provision separate local storage and
     independent off-site and offline/immutable protection. Google Drive is a candidate for
     commercial files, not the live sync tree. The independent Windows restore covered
     synthetic data only. In the local outage drill (2026-12-29), a manual worker rerun
     copied both missed points and a repeat copied none. Before unattended transfers,
     recheck authorization, test scheduled retries and alerts for failed or missed jobs,
     and obtain approval for the destination and data.
     Set `OPEN_ERP_TEST_RESTIC` and `OPEN_ERP_TEST_RCLONE`
     to verified executables for the local-only copy test in `tests/test_linux_server_kit.py`.
     Rebuild on another host; verify the complete
     tree, links, certificate hashes, totals and board positions. See the
     [3-2-1, GFS and CMMC design](./docs/workspace-and-access-roadmap.md#7-backup-and-recovery-decision-2026-12-29).
  8. **Decided (2026-12-26): the API serves the files**
     ([ADR 0029](./docs/adr/0029-api-serves-document-files.md)), not a Samba share, so employee
     and finance files keep their roles and audit and phones can use the same routes later.
     Phases: 1 the file service and 2 the Qt record file lists are **done**; 3 generated
     documents is **done**, including the Shop Board card's document list;
     4 the remaining document workflows **implemented** (see Current state
     for verification still needed); 5 copy the Drive tree, check every hash, retire the
     Drive copy **not started**. Follow-ups found while
     building it: Shop Floor can't list the folder's top level (it counts as office files); the PC
     checks the 500 MB limit before sending, but a server with a lower limit would refuse while
     the upload is still arriving, which may show as a connection error; putting back a recycled
     file is done
     by hand; changed copies left from an earlier run of the program stay in
     `%LOCALAPPDATA%\Open ERP\Opened files` but are not offered again; tests leave about 25
     temporary roots in the PC's `document_roots.json`; and `test_auth`'s audit-order test can
     fail when two entries share a time stamp (sorted by random ID).
  9. **Longest pole.** Every module needs role-checked, audited server routes before production
     can move. Shared routes are written once; server mode adds the role check and the audit
     entry (`erp_api/server_routes.py`). Done: batch A (order to ship), batch B (Quality
     Builder, Material Certs, Metrology, Time Tracker, Employees) and batch C (Material Planner,
     Tooling, Crystal Ball, Expenses, Finance/Ledger, Sales), so every desktop screen opens on a
     server. Shop Floor answers blank prices, costs and contact details. Time Tracker needs the
     account linked to an employee (`auth_admin --employee`) and shows only that employee's time
     unless the role is Admin. Finance close/reopen record the signed-in person; reopen is Admin
     only; bank files must be uploaded. Batch D (setup and files) is done too: Session Timeout,
     To Do Settings, Margin Colors, the CPI update and Folder Cleanup need the Admin role;
     snapshots and Backup Settings need a setup administrator; restore and accounts stay on the
     server PC; drafts stay on each PC per workspace and account; the idle lock uses the
     server's timeout (read at sign-in, so another PC's change applies at the next sign-in).
     None of this has run against a live PostgreSQL server yet. See the
     [roadmap](./docs/workspace-and-access-roadmap.md#3-server-side-permissions).
  10. **Done (2026-12-23): server accounts in Qt.** **Database > Server Accounts...**
      (`master_qt/server_accounts.py`) replaces the greyed-out Users & Permissions on a server
      for setup administrators: accounts with role, employee and status, New Account, Turn
      Off/On, Reset Password, Signed In Now (Sign Out Selected) and History. **Owner decision:**
      an owner-level administrator (setup administrator plus the Admin role) can also give,
      change or remove roles, link employees and reset role holders' passwords from any PC.
      Each such request carries their own password (`confirm_password`); a wrong one counts
      against the account's sign-in limit, a right one gives its try back. Giving a role sets
      a fresh password for that account, as `auth_admin --role` does; your own role and password
      stay on the server PC. New routes: `PUT /v1/auth/accounts/{id}/role` and `/employee`; the
      account list now includes role and employee (`erp_api.accounts.change_role`,
      `change_employee`, `reset_password`). Setup-only administrators still cannot hand out
      access. Tested on a disposable PostgreSQL 17 cluster, not the shop server.
      (Since ADR 0030 accounts hold several shared roles: `PUT /v1/auth/accounts/{id}/roles`.)
  11. **Server/desktop version check (owner-requested 2026-12-23), after 0.4.5.** The
      handshake already compares `API_VERSION` (`erp_api/app.py`) with the desktop's
      (`master_front_end/workspace_connection.py`, `workspace_startup.py`), but it has been `"1"`
      since the start and never changes, so a mismatched server and PC fail midway instead of
      saying which to update. Raise a contract number whenever requests, fields or tables change
      (not for layout-only desktop changes or server-only fixes), report it with the app version,
      and have the PC name the side to update. Keep changes additive and update the server first,
      so older PCs (and a phone app updated on its own schedule) keep working. Then drop the
      install guide's "No version check" known limit and its "always match versions" rule.
      **Released in 0.4.9 (2026-12-30)** from the owner's agreed plan
      (2026-12-29):
      - [x] Phase 1, the check: `erp_api/compatibility.py` (`CONTRACT`, `OLDEST_CLIENT_CONTRACT`,
        the `X-Open-ERP-Contract` header), open `GET /v1/compatibility`, 426 on every other
        route, and `tests/test_api_contract.py` with its recorded route list
        (`api_contract.json`). The desktop checks before sending a password. An older app can
        no longer lower a recorded schema version (`qms_common.database.record_schema_version`).
      - [x] Phase 2, the matching install: each release carries `OpenERP-contract-<n>.txt`
        (`packaging/build.ps1`); a desktop signed in to a server holds updates the server
        would refuse, and a refused sign-in offers the newest matching release
        (`master_front_end/updates.py`, `master_qt/updates.py`, `master_qt/connection.py`).
        The owner chose Setup only, no separate uninstall step.
      - [x] Phase 3, the administrators' message: the server notes newer releases after the
        right password (`erp_newer_clients`, `accounts.note_newer_client`); setup
        administrators see **Newer Open ERP Desktops** after the backup check
        (`master_qt/newer_desktops.py`). The owner chose: Plan Update only closes it until the
        next sign-in; Skip This Version is an audit event and hides older versions too.
      - [x] Published `OpenERP-contract-1.txt` with 0.4.9; training server confirmed contract 1.
      - [ ] Try a real older and newer
        installed build against a server (including an older desktop opening the newer one's
        settings). 0.4.8 and older lack the schema guard: after going back to one, don't open
        local workspaces.
      - [ ] Not built: the server shelf (matching installers kept on the server) for when
        GitHub can't be reached.
      **The agreed plan (owner, 2026-12-29):**
      - The contract number works like a drawing revision: it goes up only when requests,
        fields or rules change, not for screen-only changes, desktop-only math or server fixes.
      - Before sign-in, the PC asks the server for its contract and the oldest contract it still
        accepts. The server also checks every request, so any client language gets a clear
        "update required" answer.
      - Desktop too old: offer the update. Desktop newer than the server: hold its own updates,
        then offer to remove this version and install the newest release that still matches
        the server (or Cancel). The desktop finds it in the GitHub release list, where each
        release carries a small label file with its contract number; the release with the
        server's own version number always matches. The server shelf (matching installers
        kept on the server) is the fallback when GitHub can't be reached.
      - Removing the newer version keeps settings, saved server connections and drafts. Save
        or finish work before downgrading. Test that an older desktop opens the newer one's
        settings; nothing in the installer blocks a downgrade, but it is untested.
      - Server administrators see a sign-in message, next to the backup warning: which newer
        desktop versions tried to connect, who and when, with Plan update or Skip this version
        (a later version shows a new message). Record attempts only after a valid password.
      - Never let an older app lower a recorded database schema version.
- [ ] **Retire Tk** ([ADR 0027](./docs/adr/0027-qt-only-desktop-client.md)), in order:
  1. Tk-free core: `erp_api` and `master_qt` import without tkinter, and Qt stops importing
     `master_front_end`. The API is done (`qms_common.session_core`); Qt's remaining importers
     are listed in `tests/test_toolkit_boundaries.py`.
  2. Remaining gaps from the
     [cutover checklist](./packages/master-qt/README.md#cutover-checklist): local-timeout draft
     safety, the in-process measurement accessory settings hook, the packaged self-test,
     gauge capture on real hardware and the remaining Qt guided-tour pages and tester checklist.
  3. One-week Qt shop trial on both PCs; the 0.3.x Tk installer stays available.
  4. Remove Tk screens, tests, the standalone Metrology/Inspection launchers and Tk/Tcl.
  5. Redesign testing: a parallel test set with a log of run times and failures.
  The assistant hooks (item 15), PostgreSQL chooser and server administration don't block it.
- [ ] **API / PostgreSQL:** verify API workflows and pre-delete snapshots on PostgreSQL, and
  continue schema-migration and read/write parity work. The erp-api tests can now run on
  PostgreSQL (`OPEN_ERP_TEST_POSTGRESQL_BIN`); 247 pass there, including Part Build deletion's
  real pre-delete `pg_dump` snapshot. The phone certificate-at-saw link
  (`job_material_certificates`, schema v6) passed its tests on a disposable PostgreSQL cluster
  but has not run in a live PostgreSQL workflow. Invoicing historical Quote/Part pricing
  and Part Builder deletion are now API-backed; employee profile editing and local PDF/document
  operations remain outside that boundary. Metrology has an isolated PostgreSQL API round-trip;
  broader workflow coverage and production deployment readiness remain open. Keep SQLite as the
  normal single-user path.
- [ ] **Phone cert-at-saw follow-ups:** decide who may correct or remove a job's certificate
  link and how that is audited; add a phone client (Android) on the three routes in the
  [API README](./packages/erp-api/README.md#phone-certificate-at-the-saw); support more than one
  certificate per job if the shop needs it.
- [ ] **Owner acceptance testing of assemblies** (shipped in 0.2.16): Part Builder Sub Component
  BOM and pricing policies, Quote Builder assembly price boxes, component jobs, travelers and Shop
  Board cards, Master Schedule hierarchy. Every PC must run 0.2.16 or later before using
  assemblies (Job Builder's database gains additive columns and tables). Afterwards, remove the
  assembly test PO lines and jobs from the shop database: list them and get confirmation first.
- [ ] A shop-default setting for the assembly pricing policy (only per-part today).
- [ ] Job Builder shelf stock ideas: Crystal Ball multiple lines (to be discussed) and a
  fill-from-stock job without a traveler.
- [ ] Measurement modules, on a PC with the hardware: test an in-app module update end to end
  (**Help > Check for Updates...** offering U-WAVE 0.2.1), collect logs for a receiver that is slow
  to wake and a Bluetooth link that drops quickly, and check two-gauge measurements on real gauges.
- [ ] Owner: photograph a completed material tag (3D-printed tag with its material label and tag
  tie) and add the picture to the wiki's **Hardware and Accessories** page, section "Material tags
  and tag ties". Wiki pages live in their own git repository, `Open-ERP-DEV.wiki.git`.
- Version 0.2.17 release preparation corrects `README.txt` in the Downloads support-files
  zip: the STEP models measure about 2.6 x 4.4 in (66 x 111 mm), fitting the 62 x 88 mm material
  label without trimming. Model/layout files are unchanged; their legacy filenames are retained.
- [ ] Low priority: Tk's `__main__.install_error_handler` opens one modal dialog per occurrence of a
  repeating exception.
- [ ] Before a wider public release: choose a new project name ("OpenERP" was Odoo's former name)
  and check it for trademarks. Keep the installer's `AppId` so upgrades still work, and plan for
  the `%LOCALAPPDATA%\Open ERP` module folder, `Documents\Open ERP Example`, the updater's
  repository names and the `OPEN_ERP_*` settings. Decide whether outside contributions need a
  contributor agreement.

## Conventions

- **Tk is frozen** ([ADR 0027](./docs/adr/0027-qt-only-desktop-client.md)): fix Tk bugs only.
  Put new behaviour in plain modules that import neither tkinter nor Qt, used by the API and
  Qt. Don't add tkinter or `master_front_end` imports to `erp_api` or `master_qt`;
  `tests/test_toolkit_boundaries.py` fails on new tkinter importers. When a split removes one,
  delete it from that test's list.
- **Example data only.** Tests, documents and examples use made-up customers, people and part
  numbers (see `master_front_end/example_data.py`). Never paste anything from a real database.
  Check spreadsheets and Word files too: their cells and their properties (author, saved folder).
- **Test isolation.** The root `conftest.py` points `OPEN_ERP_DATABASE_PATH`, `APPDATA`,
  `OPEN_ERP_MODULES_HOME` and `OPEN_ERP_QT_SETTINGS` (Qt preferences, otherwise in the registry)
  at temporary locations, so tests never reach real data, settings or installed
  modules. Redirect any new such path there. It also restores Metrology's own database
  selection after each test, because any Metrology screen sets it for the whole process.
- **Test safety nets.** `tests/test_static_names.py` fails when source code uses a name it never
  imports or defines (otherwise it only crashes when that line runs). Qt tests answer unexpected
  message, input and file pop-ups and fail (`@pytest.mark.real_dialogs` opts out). A real
  `QMenu.exec` still waits forever offscreen: replace the module's `QMenu` with a subclass whose
  `exec` records the menu (see `test_finished_cards_print_a_job_tag_with_the_packing_label`).
- **Builder screens** keep header values in Tk variables; only `_read_header_into_*` copies them
  into the model. Calling `_write_header_from_*` without reading first (or a confirmed discard)
  wipes what was typed.
- **Shortcuts:** modules share one main window, so bind module shortcuts with
  `qms_common.gui_helpers.bind_within`, never `winfo_toplevel().bind`. Don't call `focus_get()` in
  key or focus handlers (it raises inside combobox drop-downs).
- **Saving:** use `qms_common.save_shortcut.SaveButton` for normal Save actions; Ctrl+S presses the
  visible editor's button. Screens with a Save also implement the session protocol
  (`qms_common/session_core.py`; Tk's unattended save is in `qms_common/session.py`) so an idle
  timeout can save or draft their work.
- **Tables:** use `qms_common.column_layout.ColumnLayout` for movable column headers, with a stable
  settings key per view. Plan Setup's Image column must stay visible; add type-specific columns
  only when needed (`_update_indicator_columns`).
- **Dialogs** are centred with `qms_common.gui_helpers.center_window`. The main window's menu is a
  themed in-window ribbon; don't go back to a native menu bar (it ignores dark mode).
- **New module tables** must be added to `qms_common/database.py`'s `_export_module_tables()` and
  `erp_api/recovery.py`'s `_RESTORE_TABLES`. Check required table groups and legacy exports too.
- **Reconciliation** periods with blank opening and closing balances are interim (unknown, not
  zero); use `is_interim` and `balance_summary`.
- **Workflow:** during a session, keep a list of changes and run targeted tests. Before committing
  a group of changes, do one documentation pass (READMEs, user guide, guided tour) and run the
  full suite. **Before every full-suite run**, open the [live test dashboard](./tests/progress.html)
  in a browser, then run `.\.venv\Scripts\python.exe .\tests\run_parallel.py` from the repository
  root (about six areas at once, longest first; the Qt and API tests split into groups once they
  pass about three minutes). Leave the page
  open to follow progress. `.\.venv\Scripts\python.exe -m pytest --dashboard -q` runs everything
  in one process instead. Targeted runs do not need `--dashboard`.
- **Guided tour:** `tour/build_tour.py` screen-grabs the live screen and can capture the desktop by
  mistake. After regenerating it, compare each page image's size with the last release and look at
  any outlier.
- **Releases:** `git fetch` and check ahead/behind before the full suite and build (another machine
  may have pushed). Commit before building: the source zip is `git archive` of the commit. Tag the
  release commit here, attach the source zip to every release, and write `SHA256SUMS.txt` with LF
  line endings only. If Windows blocks the packaged build ("Application Control policy"), read the
  Code Integrity events and retry once, then ask the owner; never bypass the policy.
- **PostgreSQL driver on Windows:** if Application Control blocks `psycopg-binary`'s `pq` module,
  put the installed PostgreSQL `bin` folder (with `libpq.dll`) on the user PATH. Psycopg then
  falls back to its pure-Python implementation; the adapter and backup tests should collect.
