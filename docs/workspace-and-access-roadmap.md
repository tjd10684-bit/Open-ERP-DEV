# Workspace, Startup, and Access Roadmap

Agreed direction: one Open ERP application, two deployment modes, and one identity model.
Workspace selection answers **where to connect**, sign-in answers **who is connecting**,
and permissions answer **what they can do**. This is a working checklist, not a record
of shipped features. Mark items complete after their acceptance checks pass.

## 1. Workspace selection and startup

- [x] Present local and example workspaces in the desktop startup picker. Preserve
  creating a local workspace, opening existing SQLite files, and preselecting the
  saved file. Standalone module pickers still use database terminology.
- [x] Persist a stable UUID in each workspace's suite metadata and expose it through
  the API. Moving a database file preserves its identity.
- [x] Provide an explicit **Copy as New Workspace** action that preserves database contents
  and assigns a new ID. When a selected file matches an identity already saved in the picker,
  let the user create a separate copy, retain the identity for a move/restore, or cancel.
- [x] When local API mode is enabled, verify API health and compatibility before
  starting the shell. Report failure without falling back to direct access.
- [x] Add server workspace profiles and verify API version, workspace identity and account
  before allowing the desktop setup pilot to open.
- [x] In local API mode (the default from 0.3.0), start the loopback API and move module schema preparation
  to its host-side callback. Verify workspace identity, readiness and API compatibility
  before opening the shell; failures return to the chooser without direct-database fallback.
- [ ] Move first-time SQLite file recognition and legacy sign-in schema access behind
  the API as part of replacing the current picker authorization callback.
- [x] For server workspaces, verify HTTPS certificates and refuse redirects; the desktop
  never needs PostgreSQL credentials.
- [ ] Add a connection wizard for new PCs (decided 2026-12-26). An administrator's connection
  code carries the server address and the shop certificate authority's fingerprint; Open ERP
  downloads the authority, refuses it unless it matches, and keeps its own copy per server, with
  no administrator rights or Windows trusted list. Built 2026-12-28: **Connection Code...** on
  the Qt chooser's Private Server tab and in Server Accounts (now **Server Access**), and an API route open before
  sign-in. The same day a PC outside the shop added the shop's server with a code over Tailscale
  and signed in, which covers remote employees too (the server's shop address works through
  Tailscale since 2026-12-27, and access rules limit remote people to Open ERP). Release 0.4.8
  (2026-12-28) brings the button to the other PCs through the update check. Next: a PC in the
  shop, then invites where people set their own password. Plan in the HANDOFF's Open work.
- [x] Verify existing SQLite workspaces, legacy workspace-ID creation, startup flow,
  and that choosing an example workspace remains isolated from live data.

## 2. Sign-in, account setup, and recovery

- [x] Separate user accounts from Employee Registry records, with an optional link.
  Disabling an account must not remove employee history. Support non-employee users.
- [x] Keep sign-in optional for personal SQLite workspaces and require a user session for
  server-mode API requests other than login and the certificate-authority download that checks
  a connection code. Treat employee numbers as identifiers, not credentials.
- [x] Choose the initial sign-in method: username/password for server accounts. Keep
  personal SQLite sign-in optional and preserve the existing employee-number option.
  Employee numbers identify an employee; they are not credentials. The first server
  administrator is provisioned through a trusted, one-time server-local setup.
- [x] Add server user accounts, password verification, first-admin provisioning, and
  revocable sign-in sessions. Keep the API's current loopback application token and
  standalone SQLite sign-in behavior unchanged during this phase.
- [x] Provide administrator-only account creation, activation/deactivation, and password
  resets. In an emergency, a trusted server operator can reset an existing active
  administrator locally. Never grant access because no administrator exists.
- [x] Rate-limit server logins by username and client address. Validate trusted proxy
  configuration as part of remote deployment.
- [x] Verify that disabling or changing accounts cannot leave the workspace without
  an active administrator or accidentally open access.
- [x] Integrate desktop server sign-in and first-run administrator setup for company,
  host-managed shared documents and backups, and user onboarding.
- [x] Bring account onboarding to the Qt client. In Windows 0.6.0 owners (setup administrators
  with Users & Permissions) manage accounts and roles under **Administration > Users & Permissions**.
  **IT & Systems > Server Access** has sessions, history and connection codes; setup administrators
  without owner rights retain restricted account controls there.
- [x] Serve only business routes that have been checked for server use (`SERVER_ROUTES` in
  `erp_api/server_routes.py`); the rest answer 404. Preserve local and example workspaces.

## 3. Server-side permissions

- [x] Expose the Master Schedule's Schedule, Calendar, and Board views to role-authorized
  server users. Enforce reads and writes on every API request; omit financial and comment
  fields from Shop Floor data.
- [x] Grant server accounts one or more of the shared roles from the trusted host, or from a PC
  by an owner-level administrator who confirms with their own password. The desktop builds its
  usual access from the roles; setup administration stays separate.
- [x] Standard, editable roles ([ADR 0030](./adr/0030-standard-editable-roles.md)): 11 templates in
  one role list that desktop sign-in and the server share; the shop can change them and add its
  own. Several roles per person. The server enforces Prices, Make changes and Everyone's time,
  and refuses rather than over-shares a route without a no-price view.
- [x] Give Qt setup administrators an **IT & Systems** sidebar group even without a
  business role. **Administration** follows Users & Permissions in the business roles independently.
  Both can read the idle timeout; changing it requires a role with Users & Permissions.
- [ ] Carry forward individual overrides: per-user Allow/Deny toggles that the server enforces
  too (custom roles are done; overrides still apply only to desktop sign-in). Accounts linked to an employee
  already follow the desktop's own-quotes and own-time rules on the server.
- [x] Make the API the authority for the enabled schedule and board reads and writes. Derive identity and effective
  permissions from the session, not desktop-supplied flags. Keep the desktop's menus
  and controls in sync with what the user can do.
- [x] Enforce record and field restrictions at the API boundary. Shop Floor schedule and
  board responses omit financial fields, comments, and invoice records.
- [x] Test allowed and denied schedule and board operations through the desktop and direct API requests.
  Do not allow the pilot's shared application token to bypass employee permissions.
- [x] Let a signed-in phone attach a material certificate to a job at the saw: traveler lookup,
  certificate lookup and an audited attach, each open to any business role. One certificate per
  job for now. Still to decide: who may correct or remove a link, and how that is audited.
- [x] Write each shared route once for both modes: server mode adds the role check and the audit
  entry automatically, and tells the desktop which screens it serves (`/v1/auth/me` `modules`).
- [x] Batch A, order to ship: Contact Registry, Part Builder, Quote Builder, PO Builder, Job
  Builder, Invoice Builder and the full Master Schedule (Blankets, Quotes, payments). Shop Floor
  answers blank prices, costs and contact details, and the server will not start if a route Shop
  Floor can reach has no view. Any role can read Company Profile; only setup administrators
  change it. Still to do: a live PostgreSQL run through the Qt desktop.
- [x] Batch B, shop floor: Quality Builder lookups (Shop Floor gets no prices), Material Certs,
  Metrology (Asset Tag settings need a role with Users & Permissions), Time Tracker and Employee Registry. The
  trusted host links an account to an employee (`auth_admin --employee`); Time Tracker then
  shows only that employee's time, except for roles with Everyone's time.
- [x] Batch C, office: Material Planner, Tooling Library (with Fusion import), Crystal Ball (with
  the pricing report folder), Expenses, Finance, the General Ledger and Sales. Month close and
  reopen record the signed-in person; only a role with Users & Permissions reopens. Bank files arrive as uploads
  the server copies. Shop Floor cannot open these screens.
- [x] Batch D, setup and files: Session Timeout, To Do Settings, Margin Colors, the CPI update and
  Folder Cleanup (with its reminder) need a role with Users & Permissions; recovery snapshots and Backup Settings
  need a setup administrator. Restoring snapshots stays on the server PC.
  Document Folder only finds the folder the server PC set up. Drafts stay on each PC, per
  workspace and account. The idle lock uses the server's timeout, read at sign-in.
- [ ] Serve the document folder through the API (`/v1/files`,
  [ADR 0029](./adr/0029-api-serves-document-files.md)), in both modes. Each area of the folder
  follows its screens' roles; deletes and replaced versions go to a 90-day recycle area; changes
  are audited, and downloads too for finance and employee files. Done (2026-12-26): the file
  service and the Qt record file lists (Part Builder drawings, PO customer documents, job
  documents, employee files), which open a private copy and send changes back. Done
  (2026-12-28): the API makes and files generated documents, including document packets
  (`/v1/generated`). Still to move: the Shop Board card's document list, Quality's inspection
  reports, then the remaining document actions.

Master Schedule follows the local roles; refine it later if needed:

| Area | Shop Floor (`master_schedule`) | Office and Admin (`master_schedule_full`) |
| --- | --- | --- |
| Tabs enabled on server | Calendar and Board | Schedule, Blankets, Quotes, Calendar, Board |
| Schedule prices, billing, invoice details | Hidden | Visible |
| Board moves, routing, machines | Allowed | Allowed |
| Schedule status, comments, close/reopen | Not available | Allowed |
| Payments, blanket closeout, opening linked jobs, invoices and quotes | Not available | Allowed |

The server Master Schedule in the Qt desktop now matches the desktop for each role. Local SQLite
behavior is unchanged.

## 4. Sessions and audit history

- [x] Support server-workspace sign-out, configurable idle lock with a two-minute warning,
  manual lock, and user switching. Close the Master Schedule and clear the client session
  when locked.
- [x] Recheck the active account and role while connected. Close the Master Schedule and
  update available screens when the session is revoked or its role changes.
- [x] Rebuild the server Master Schedule when switching users; verify the new view starts
  with clean filters/selections and only data and tabs permitted for the new role.
- [ ] Keep any future drafts or other module state isolated by workspace and user. Server
  workspace drafts already are: each PC keeps them in a folder per workspace and account.
- [x] Allow administrators to view active sessions and revoke another user's session.
  Account deactivation and password changes also revoke sessions; keep the current
  administrator session protected from revocation in this panel.
- [x] Record server-verified actors and UTC timestamps for server account changes and
  administrator session revocations, company-profile/backup-policy changes, and backup
  snapshots; show recent history to administrators. Mark trusted-host role and recovery
  actions as host actions rather than attributing them to a user. Commit setup database
  edits with their audit entries; stage snapshots, recheck the administrator session
  at publication, and withdraw the new snapshot on audit commit failure.
- [x] Audit server-enabled Master Schedule comments/status/close/reopen and Shop Board
  route, progress, station, and machine changes with the verified actor and server timestamp.
  Commit these database edits and their audit records together; reject the edit if the
  session, role, or audit write fails before commit.
- [ ] Audit additional sensitive business changes as their server routes become available:
  stock changes, PO due-date edits, invoice deletion, journal posting, and other permissioned writes.
  Every change saved through a served shared route is now audited automatically (person, time,
  route and record path), which covers PO due-date edits, invoice deletions, stock changes,
  journal posting and period close. Not yet
  covered: writes from background threads a route starts, and direct `sqlite3.connect` writes.

## 5. Granular permissions and migration

- [ ] Add action-level permissions where needed first: PO delete/cancel, pricing
  visibility, reconciliation, journal posting, period close, and financial exports.
- [ ] Document and test moving a local workspace to the server, including identity,
  employee links, roles, document links, backups, and recovery. Do not treat legacy
  employee numbers as credentials. The database move is built and tested
  (`python -m erp_api.server_migration`, [postgresql-server.md section 6](./postgresql-server.md#6-migrating-an-existing-sqlite-database));
  the separate desktop retirement command is built. Document migration, a complete
  cutover rehearsal and a Qt wizard remain.
- [x] Build the [offline Owner Export](./postgresql-server.md#owner-export): current files,
  part lookup without Open ERP, independent document folder, SQLite and readable JSON.
  Rehearsed with fictional data on disposable PostgreSQL, including work saved after migration.
- [ ] Repeat the export on the complete migration rehearsal. Disconnect the original, check
  representative part searches, record totals and document links, and reconcile any gaps.

## 6. Server rollout

- [ ] Document dedicated-server installation, database configuration, upgrades,
  backups, restore, and administrator recovery.
- [ ] Test multiple workstations, concurrent changes, disconnections, and recovery
  on a disposable PostgreSQL workspace. Recheck standalone SQLite behavior.
- [ ] Keep the production multi-user rollout disabled until authentication,
  API authorization, and session handling are verified. A working login screen
  is not sufficient.
- [ ] Check server and desktop compatibility on connect: a contract number that changes with
  requests, fields or tables, so a mismatched PC or server says which side to update instead of
  failing midway. Keep contract changes additive and update the server first.
- [ ] Add a server status window for administrators (decided 2026-12-26): API and database,
  last nightly backup, free disk space, certificate expiry, who is signed in, failed sign-ins and
  recent errors, refreshed while open. It lives in Open ERP, not a web page; Cockpit covers the
  machine itself (CPU, memory, services, updates). Plan in the HANDOFF's Open work.
  **Partial (2026-12-31):** IT & Systems > Server Health shows the service, database, backups,
  disk, certificates and connected devices (with sign-out), plus load and alerts from a
  replaceable provider ([ADR 0031](./adr/0031-replaceable-monitoring-provider.md), Prometheus
  first). Failed sign-ins and recent errors are still open.

## 7. Backup and recovery (decision, 2026-12-29)

The shop controls its documents, destinations and recovery keys. Open ERP coordinates the
database and files; a **replaceable backup provider** stores, restores, verifies and retains
recovery points. No desktop or API client depends on a particular backup product. Operators
must be able to recover with the provider's own tools even when Open ERP cannot start.

- [x] First provider built: opt-in local [Restic](https://restic.net/) on the Linux server. Capture
  a full PostgreSQL dump and the matching document tree together while writes are stopped.
  Resume the API even on failure. Restore to scratch space and compare contents before
  counting a backup as verified. Keep 14 daily points; preserve database-only snapshots.
  [Setup and restore drill](./linux-server-install.md#optional-local-restic-backup).
- [x] Linux training rehearsal (2026-12-29): temporary systemd job, forced capture-step
  timeout, HTTPS recovery, real paired backup and isolated PostgreSQL 17.12 restore.
  The API stop/start window was 1.75 s on this small training set, not a production estimate.
- [x] Enable the local paired job on the training server. The first manual run verified
  a snapshot and the existing 02:30 timer is enabled (2026-12-29).
- [ ] Confirm unattended runs produce new verified snapshots, retention succeeds and
  the API is available afterward. Monitor disk use before moving to a full document set.
- [x] Off-site feasibility trial (2026-12-29): copied two synthetic Restic snapshots to a
  second repository, excluded a pending one and recovered both from a Google Drive web
  download with separately held keys. No training or live data was uploaded.
- [x] [Direct Linux-to-Drive rehearsal](./linux-server-install.md#optional-off-site-copy-with-rclone)
  (2026-12-29): restricted `drive.file` access, two verified dummy revisions, pending
  excluded, no duplicate on retry. Full remote data check and both restores passed with
  the local test repository unavailable. No permanent transfer service or trigger.
- [x] Replace the seven-day testing authorization with a single-account Personal client
  (2026-12-29). The server renewed access without another sign-in and a separate rclone
  process confirmed read-only Drive access. No files were uploaded during the switch.
- [x] Repeat the synthetic recovery drill with the Personal client (2026-12-29). The
  same two verified IDs remained after retry, the pending point stayed local, and the
  full Drive check and both restores passed without the local test repository or key.
- [x] Prepare independent recovery materials (2026-12-29). The operator opened the
  local repository with the recovery copy, confirmed vault access on another device
  and prepared a distinct off-site password and Drive recovery materials.
- [x] Test the permanent off-site password on another machine (2026-12-29). The operator
  downloaded `Open-ERP-Backups` from Drive on Windows, matched the snapshot reference,
  checked all data and restored the one synthetic file byte for byte without the server.
  The permanent repository holds no ERP data. Keep it; do not reinitialize it.
- [ ] Before unattended transfers: recheck Drive access without signing in on or after
  2027-01-06, approve the data and destination, and prove automatic retries and alerts
  for failed or missing runs. **Partial (2026-12-29):** with a local test destination
  disconnected, two daily points verified locally. A manual rerun after reconnection
  copied both, a repeat copied none, and both restored exactly without the source.
- [ ] **3-2-1:** live workspace, independent local backup storage, and a separate off-site
  copy across two storage types. Keep one offline or protected from changes by the server.
  Choose the off-site provider with the shop; local snapshots alone do not meet this goal.
  Keep the recovery key separately and test recovery without the original machine.
  For ordinary commercial data, evaluate a dedicated Google Drive destination with
  [Restic's rclone backend](https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html)
  and [Google Drive support](https://rclone.org/drive/). Copy verified IDs only, not a
  synced live repository. Verify the independent copy and alert on missed transfers.
  The dummy test does not provide scheduled backups or deletion protection.
- [ ] **Grandfather-father-son retention:** retain 14 daily, 8 weekly, 12 monthly and
  7 yearly recovery points on independent storage, subject to the shop's contract and
  records requirements. No automatic off-site deletion in the local phase.
- [ ] Show administrators the last verified point per destination, failed or missed runs,
  space and drill results. **Partial (training server, 2026-12-30):** the setup administrator's
  sign-in warning and [local Backup Status and Retry](./linux-server-install.md#optional-backup-status-and-retry)
  passed with the real systemd watcher and paired job. Check the first monitored night
  and rehearse failure recovery before rollout. Off-site monitoring remains disabled.
  This cannot warn when the server is unreachable.
  Space and drill results are still open; disk space and backup results also show in
  [Server Health](./linux-server-install.md#server-health-and-prometheus).
  Agree acceptable work loss and downtime before adding daytime
  recovery points. Candidate targets, **not yet met or measured**: lose at most one hour
  of work (RPO), recover within two hours (RTO). Nightly backups alone cannot meet that RPO.
- [ ] Rehearse full recovery away from the original server with a complete document copy.
  The first training restore matched all rows and files present but lacked most linked
  documents. The refreshed training workspace passed local paired backup verification
  on 2026-12-30, not a full server recovery. After an independent restore, recheck record links,
  certificate hashes, balances and board positions. Keep server configuration, credentials
  and certificate recovery instructions separately. Repeat drills after major changes.
- [ ] Use [CMMC Level 2](https://www.law.cornell.edu/cfr/text/32/170.14) and NIST SP 800-171
  Rev. 2 as design references for identity, access, audit and recovery. Document evidence
  and gaps for backup confidentiality (3.8.9), protection at rest (3.13.16) and FIPS-validated
  cryptography when required (3.13.11). Before handling controlled unclassified information
  (CUI), verify the actual modules, storage, cloud offering and contract terms. Do not assume
  Restic uses a validated module or that Open ERP confers compliance or certification.
  Allow a shop to substitute its approved backup system without changing clients.

## 8. Independent releases and optional server components

**Plan (2027-01-01):** Keep one development repository. A shop should not have to stop its
server for a Windows screen change. Target **Open ERP 1.0.0** once the AI agent works reliably
in everyday shop workflows, without requiring shops to install it. The Android client is the
proposed next project, not a prerequisite for 1.0.

### Releases and downloads

- [ ] Give Windows, the Linux API server, the AI agent and later Android
  independent `MAJOR.MINOR.PATCH` versions, release tags and update checks. Plan the transition
  for installed clients and servers: the [Linux updater](../packaging/linux/update-server.py)
  currently checks the shared Latest release, requires a Windows installer and reads the
  desktop version. Preserve source verification, exclusive access and verified backup checks.
  **Partial (2027-01-01):** Windows 0.6.0 selects stable Setup releases from the list;
  reserve **Latest** for Linux 0.5.3. Next: give Linux its own version source and release
  selection, with a migration path for existing helpers before the next server release.
- [ ] Check compatibility by supported API contracts and required features, not matching
  product numbers. **Partial:** Windows 0.6.0 sign-in and role editing passed against the
  unchanged 0.5.3 API on disposable PostgreSQL. Verify Server Updates stays current, a
  server-only fix needs no Windows installer and incompatible clients get clear instructions.
- [ ] Make [Downloads](https://github.com/tjd10684-bit/Open-ERP-Downloads) the starting point
  for each product. Show its latest version, compatibility, release notes and separate links
  for first installation and upgrades. Label testing releases clearly.
- [ ] Provide a versioned Linux setup script alongside the [installation guide](./linux-server-install.md).
  Test a fresh install with a disposable workspace, separately from upgrading an existing server.
  **Partial (2027-01-01):** [server-setup](../packages/server-setup/README.md) adds text screens
  for SSH (`sudo open-erp-setup`), shipped with each server release and started by
  `packaging/linux/open-erp-setup.py`. Steps 1-15 and a live dashboard are tested against a
  practice server on Windows, and the screens run in tmux so a dropped SSH connection can be
  rejoined. Steps 1-12 were tried look-only on the training server, which fixed step 7 and added
  a stop for custom (`APPDATA`) setups. Next: try steps 13-15 and rejoining on the training
  server, then a disposable Linux rehearsal. The first
  server release containing it needs a manual update.

### Server components

- [ ] Keep the Open ERP API and PostgreSQL as the Linux core. Offer advanced backups (Restic
  and optional off-site copies with rclone), [monitoring](./adr/0031-replaceable-monitoring-provider.md)
  (Prometheus and Node Exporter) and the AI agent with its provider at setup or later.
  Preserve the standard database backup and the single-user SQLite option.
- [ ] Add **IT & Systems > Server Components** as a workspace page for setup administrators.
  Show installed versions, available updates, status, configuration and dependencies.
  An unselected component is **Not set up**, not a fault. Warn when an enabled component
  fails without interrupting unrelated ERP work.
- [ ] Install the agent once per server for Windows and future Android users. Enforce each
  signed-in user's permissions through the [application API](./adr/0025-application-api-for-every-client.md),
  never direct database access. Verify a Shop Floor user cannot retrieve hidden prices through
  the agent and that normal shop work continues with the agent absent, offline or updating.

**Current stage:** Phase 2 is complete for the private setup pilot. Phase 3 serves every desktop
screen and the Database menu's settings, document and backup commands (batches A to D) with the
shared, editable roles. Phase 4 includes server-session locking, switching,
revalidation, and administrator session revocation and account/business audit history for enabled
server routes. A live PostgreSQL run, per-account overrides on the server, and production rollout remain
gated.

Related: [Application API ADR](./adr/0025-application-api-for-every-client.md) and
[ERP API documentation](../packages/erp-api/README.md).
