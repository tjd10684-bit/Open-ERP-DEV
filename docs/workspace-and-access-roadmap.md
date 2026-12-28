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
  the Qt chooser's Private Server tab and in Server Accounts, and an API route open before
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
- [x] Bring account onboarding to the Qt client: **Database > Server Accounts...** for setup
  administrators on the same account routes, with sessions and audit history. Owner-level
  administrators (setup administrator plus the Admin role) also grant roles, link employees and
  reset role holders' passwords, confirming each with their own password (decided 2026-12-23).
- [x] Serve only business routes that have been checked for server use (`SERVER_ROUTES` in
  `erp_api/server_routes.py`); the rest answer 404. Preserve local and example workspaces.

## 3. Server-side permissions

- [x] Expose the Master Schedule's Schedule, Calendar, and Board views to role-authorized
  server users. Enforce reads and writes on every API request; omit financial and comment
  fields from Shop Floor data.
- [x] Grant server accounts the built-in Admin, Office, and Shop Floor roles from the trusted host,
  or from a PC by an owner-level administrator who confirms with their own password.
  The desktop builds its usual access from the role; setup administration stays separate.
- [ ] Carry forward custom roles and individual overrides: one permission matrix (per role, with
  per-user toggles) that the server and the desktop both enforce. Accounts linked to an employee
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
  Metrology (Asset Tag settings need the Admin role), Time Tracker and Employee Registry. The
  trusted host links an account to an employee (`auth_admin --employee`); Time Tracker then
  shows only that employee's time, except for the Admin role.
- [x] Batch C, office: Material Planner, Tooling Library (with Fusion import), Crystal Ball (with
  the pricing report folder), Expenses, Finance, the General Ledger and Sales. Month close and
  reopen record the signed-in person; only the Admin role reopens. Bank files arrive as uploads
  the server copies. Shop Floor cannot open these screens.
- [x] Batch D, setup and files: Session Timeout, To Do Settings, Margin Colors, the CPI update and
  Folder Cleanup (with its reminder) need the Admin role; recovery snapshots and Backup Settings
  need a setup administrator. Restoring snapshots stays on the server PC; Server Accounts replaces
  Users & Permissions there.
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
  documents, the retired Drive copy and a Qt wizard remain.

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
  recent errors, refreshed while open. It lives in Open ERP (Database > Server Status...), not a
  web page; Cockpit covers the machine itself (CPU, memory, services, updates). Plan in the
  HANDOFF's Open work.

**Current stage:** Phase 2 is complete for the private setup pilot. Phase 3 serves every desktop
screen and the Database menu's settings, document and backup commands (batches A to D) with the
built-in Admin, Office, and Shop Floor roles. Phase 4 includes server-session locking, switching,
revalidation, and administrator session revocation and account/business audit history for enabled
server routes. A live PostgreSQL run, custom roles, broader business permissions, and production
rollout remain gated.

Related: [Application API ADR](./adr/0025-application-api-for-every-client.md) and
[ERP API documentation](../packages/erp-api/README.md).
