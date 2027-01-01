# Open ERP API

The application API every Open ERP client uses to reach shop data (see
[ADR 0025](../../docs/adr/0025-application-api-for-every-client.md)). Screens, phones and Edgar
use the API for connected business workflows. In local API mode (the default), module schema
preparation runs on the API host. The chooser's SQLite file validation/selection and
legacy employee-number sign-in still access that local database directly; Users & Permissions
settings can be edited through the local API, but sign-in itself is not API-enforced.
The loopback application token identifies the local app, not an employee.

- **Single-user:** the desktop app starts the API on this PC with
  `erp_api.local.LocalApiServer`. It listens only on `127.0.0.1`, on a free port, with a new
  random token each time.
- **Server setup pilot:** a restricted HTTPS API lets users sign in and administrators
  prepare a workspace. It serves only the business screens already checked for server use
  ([what the server workspace opens](#what-the-server-workspace-opens)), each protected by role and audited.
  Keep the pilot on a private interface; it is not the production multi-user server.

Server-hosted API mode (`create_app(None)`) accepts database-backed user sessions instead of a
shared application token. Create a desktop client with `ApiClient.for_server(url)` before
signing in. It verifies the HTTPS certificate and does not follow redirects. Given
`authority=`, the certificate authority saved from a connection code, it trusts only that
authority for the server instead of the computer's. Sessions expire
after eight hours and can be revoked with `logout()`. Accounts are independent of Employee
Registry records and may optionally link to one. Passwords are stored as salted PBKDF2 hashes.
The desktop locks server workspaces after the configured idle timeout, checks the active
session every 30 seconds, and closes the workspace window when the session or role changes
(screens that support drafts keep unsaved work as a draft first).

A **connection code** (`erp_api.connection_code`) tells a new PC where the server is and which
certificate authority to trust: `open-erp://<host>[:<port>]?ca-sha256=<fingerprint>`. It isn't
secret. `fetch_authority(code)` downloads the authority from the server before sign-in, checks
its SHA-256 against the code, then makes a normal checked connection with it; the desktop saves
the result for that server only (`server-authorities.json` in the settings folder), never in
the computer's certificate store. `connection_code_for(client)` makes and checks the code for
the server an administrator is signed in to.

### Start a private HTTPS setup pilot

**On the shop's Linux server**, follow the
[Linux server install guide](../../docs/linux-server-install.md) instead. It does these steps
with the install kit in [packaging/linux](../../packaging/linux). The steps below describe each
piece in general terms, with Windows examples.

1. Select the workspace on the **host**: run `python -m erp_api.server_database save` under the
   OS account that will run the API, or set `OPEN_ERP_DATABASE_PATH` to an existing disposable
   SQLite file for testing. The command signs in once, refuses a database Open ERP cannot use
   (no right to create tables, or tables from another program), and saves the connection as
   that account's default. On a Linux host, `--peer` signs in as the Linux account through
   PostgreSQL's local socket, so no password is stored; otherwise it asks for the password and
   keeps it in the OS credential vault. It prints the connection ID used by scheduled backups.

   ```bash
   python -m erp_api.server_database save --peer --database open_erp --username openerp
   python -m erp_api.server_database save --host 127.0.0.1 --database open_erp --username open_erp_app
   python -m erp_api.server_database show
   ```

   Saving again with the same host, port, database and login keeps the connection ID (for
   example after a password change). The desktop does not need these settings or any database
   credentials.

   To start from the shop's existing desktop workspace, move its SQLite file in now, before
   any account exists: `python -m erp_api.server_migration check <file>` rehearses and undoes
   the move, then `python -m erp_api.server_migration move <file>` keeps it. Save the printed
   SQLite SHA-256 for `retire` on the original desktop after verifying production. Neither
   `check` nor `move` retires anything or transfers files. For legacy notes use
   [copy-sales](../../docs/postgresql-server.md#copy-legacy-sales-files). See
   [postgresql-server.md section 6](../../docs/postgresql-server.md#6-migrating-an-existing-sqlite-database).
2. Bootstrap the administrator as described below. Run the server as the same host OS account
   so it uses the intended workspace, credential vault, and document-folder settings.
3. Use a certificate whose name matches the server URL and whose issuer the desktop trusts,
   either through a connection code or the PC's certificate store. For connection codes, set
   `OPEN_ERP_CA_CERTIFICATE` to the issuer's public certificate (default
   `/etc/open-erp/tls/shop-ca.crt`, where the Linux kit puts it) so the server can hand it out.
   For a loopback-only trial with a certificate for `localhost`:

   ```powershell
   python -m uvicorn erp_api.server_pilot:create_pilot_app --factory --host 127.0.0.1 --port 8443 --ssl-certfile "C:\TLS\server.pem" --ssl-keyfile "C:\TLS\server-key.pem" --no-proxy-headers
   ```

   For a private workstation pilot, bind explicitly to the host's private address, limit
   access with the host firewall, and set `OPEN_ERP_PILOT_HOST` to the certificate's exact
   DNS name. Do not bind a public interface or turn off certificate verification.
4. In the desktop's workspace chooser, open the **Private Server** tab and sign in; a new PC
   first adds the server with **Connection Code...**. In the Qt desktop, the Database menu has
   Company Settings, Document Management (with business modules) and Database & Backups.
   Owners create accounts in **Users & Permissions**. Setup administrators check and copy
   the connection code for other PCs in **Server Access** (see
   [Server account setup and recovery](#server-account-setup-and-recovery)). Accounts
   given business roles can open the screens described in
   [What the server workspace opens](#what-the-server-workspace-opens).
5. To initialize or locate the shared folder, run this on the API host with its workspace
   configuration, then check **Shared Documents** in the desktop:

   ```powershell
   python -m erp_api.server_pilot --document-folder "D:\Open ERP Documents"
   ```

   It sets up the folder only for a workspace that has none yet. A workspace that already has a
   document folder (for example one moved from SQLite) needs that folder's hidden
   `.open-erp-root` file in the given folder; otherwise the command reports that the folder is
   not marked as an Open ERP document folder.

6. For PostgreSQL, configure `OPEN_ERP_POSTGRES_BACKUP_DIR` and install `pg_dump` (or set
   `OPEN_ERP_PG_DUMP` to the executable). Create a test backup from setup. Schedule and verify
   routine backups on the host using `python -m qms_common.postgresql_backup --connection <saved-credential-id>`
   or the site's backup system. Coordinate document backups separately or use the
   [optional local Restic job](../../docs/linux-server-install.md#optional-local-restic-backup)
   on Linux. API snapshots remain database-only. A test backup is not a schedule or a
   restore test. The SQLite test snapshot contains an intact database copy;
   the separate SQLite JSON exports are not a server-account recovery format.

### Offline owner export

With owner approval and the API stopped, the API host account can run
`python -m erp_api.server_migration owner-export <new-absolute-folder> --confirm EXPORT`.
This writes an **unencrypted** document tree, offline part-number finder, single-user SQLite
workspace and readable JSON to protected storage. It does not switch workspaces or expose
an HTTP endpoint. Exit 3 means available files were saved but links need attention.
Follow the [owner export procedure](../../docs/postgresql-server.md#owner-export).

### Server account setup and recovery

- On the trusted server host, run `python -m erp_api.auth_admin` from an interactive terminal
  under the same workspace configuration as the API. Verify the displayed database before
  entering credentials. Bootstrap succeeds only while no accounts exist. Setup tools that have
  already asked for the answers and confirmed the password add `--answers-stdin`: the command
  then reads the username, then the password (once) or employee number, one per line from
  standard input, without prompts.
- Through the API, a signed-in setup administrator can list and create accounts, disable or
  re-enable them, and reset passwords for accounts without a business role. Use the `is_admin`
  flag at creation to provision a second administrator. In Qt, **IT & Systems > Server Access**
  lists who is signed in (with Sign Out Selected), the audit history and the connection code
  for new PCs. Setup administrators without owner access manage sign-ins on the **Accounts**
  tab here. `auth_admin` creates only the first administrator.
- An **owner-level** administrator (a setup administrator who also has a role with Users &
  Permissions, such as Admin) manages **Accounts** and **Roles** in **Administration >
  Users & Permissions**. They can also give, change or remove other accounts' roles, edit
  shared roles, link any account to an active employee and reset role holders' passwords.
  Each such request carries the administrator's own
  password (`confirm_password`): a wrong one counts against the account's sign-in limit (a right
  one does not), and the change is recorded in the audit history under that person. Giving roles
  sets a fresh password for that account, as on the host, so whoever created it cannot keep
  using it; it signs the account out everywhere. Your own roles and password stay on the server
  PC. Linking an employee signs the account out of its other
  sessions.
  The API refuses to disable the last active administrator. Disabling an account does not
  change Employee Registry records.
- If no administrator can sign in, a trusted server operator can run
  `python -m erp_api.auth_admin --recover` against the API's workspace. This only resets an
  existing active administrator; it does not create, reactivate, or promote accounts.
  There is no network recovery endpoint. Both kinds of password reset and account
  deactivation revoke all sessions for the affected account.
- Sign-in allows five attempts per normalized username and 30 per client address in a
  60-second window, including successful attempts. Limits are shared by API workers using
  the workspace database. A throttled request returns `429` with `Retry-After` in seconds.

### Grant business roles

Server accounts and desktop sign-in share one list of roles, kept in the workspace database
([ADR 0030](../../docs/adr/0030-standard-editable-roles.md)). A new workspace starts with 11
templates: Admin, Office, Shop Floor, Estimating & Sales, Production Supervisor, Quality,
Accounting, Engineering / Programming, Shipping & Receiving, Human Resources and Auditor (view
only). The shop can change what any role includes, rename or delete it, and add its own. A
person can hold several roles and gets everything any of them allows.

On the trusted API host, confirm the database shown by the command and enter the username of an
existing server account. Give a role id or name; repeat `--role` for several roles:

```powershell
python -m erp_api.auth_admin --role shop_floor
python -m erp_api.auth_admin --role "Shop Floor" --role quality
python -m erp_api.auth_admin --role admin
python -m erp_api.auth_admin --role none
```

`none` on its own removes every role; an unknown name lists the roles there are. The Admin role
is business access only; it does not make an account a setup administrator, and
setup administrators receive no role automatically. When granting a role or resetting a role
holder's password, set a fresh password on the host using the corresponding command; it
invalidates previous sessions. Desktop password resets of role holders need an owner-level
administrator who confirms with their own password, so a setup-only administrator cannot take
over a role holder's account. An owner-level administrator can also grant roles from
**Users & Permissions > Accounts > Give Roles...** (see above). Selecting `none` removes business access,
not setup access. Turn off the account to block sign-in. The API reads the account's current
roles on each request, so a role edited on another PC applies at once. Saving role permissions
also signs out other sessions using the changed roles. Reopen or sign back into the desktop pilot to
refresh the link and preview.

### Link an account to an employee

Time Tracker on a server needs the account linked to its employee record. On the trusted API
host, enter the account's username and the employee's number (leave the number blank to remove
the link):

```powershell
python -m erp_api.auth_admin --employee
```

The employee must be active. Linking or unlinking signs the account out everywhere and is
recorded in the audit history as a host action.

### What the server workspace opens

The Qt desktop opens these screens on a server workspace. The older Tk window still opens only
its Master Schedule.

Each role is a set of permissions: the screens it opens plus four rules the server enforces.

| Permission | Without it |
| --- | --- |
| Users & Permissions | Can't change roles or Admin-only settings. |
| Prices, costs and contact details | Sensitive fields are sent blank. Screens and document areas not checked for price-free access are refused (403). |
| Make changes | The role can look but not save (403 on every change). |
| Everyone's time and quote follow-ups | Time Tracker and quote follow-ups show only the account's own. |

| Template | Screens and rules |
| --- | --- |
| Admin | Everything, including Users & Permissions, Metrology's Asset Tag settings and reopening a closed Finance month. |
| Office | Every screen, prices and changes, but only their own time and not Users & Permissions. |
| Shop Floor | Job Builder, Quality Builder, the Master Schedule's Calendar and Board and their own time; no prices. |
| Estimating & Sales | Contacts, Part, Quote and PO Builder, Sales, Crystal Ball and the full Master Schedule. |
| Production Supervisor | Jobs, inspection, Material Planner, Part Builder, tooling, certificates, gauges and everyone's time. |
| Quality | Job and Quality Builder, Metrology Library and material certificates. |
| Accounting | Invoices, expenses, Finance, Sales, contacts, POs, the full Master Schedule and everyone's time. |
| Engineering / Programming | Part and Job Builder, Quality Builder, tooling, certificates and gauges. |
| Shipping & Receiving | Job and Quality Builder, certificates and contacts (so it has prices and contact details). |
| Human Resources | Employee Registry and everyone's time. |
| Auditor (view only) | Every screen, price and person, but no changes. |

The office-type templates also include the Master Schedule calendar and board and their own
time. `GET /v1/auth/me` lists the account's `roles`, its combined `permissions` and the screens
served in `modules`, and the desktop offers only those. The Database menu's settings, document
and backup commands follow the roles too (see below).

- **A role without prices sees no prices, costs or contact details.** PO line prices, part-build
  charges and costs, and contact addresses, phone numbers, emails, terms and people are sent
  blank. Schedule and board answers also omit invoice details and comments. Shop Floor can still
  save jobs and travelers and update board progress, routing and machines. The server fails
  closed: a route without a no-price view answers 403 to such a role rather than everything.
- **Time Tracker shows only the account's own time** unless a role has everyone's time. The
  server refuses to list, open, save or delete another employee's work sessions, and an account
  without a linked employee gets 403 ("Link this account to an employee on the server PC before
  using Time Tracker."). Saves use the checked save (`/v1/time-sessions/{id}/checked`).
- **Finance records who closed or reopened a month** as the signed-in person: the linked
  employee's name, otherwise the username, not a name typed on the PC. Only a role with Users & Permissions can
  reopen a month. Opening balances keep the typed "Confirmed by" name, the person who checked
  the figures. Bank statement files must arrive through the upload routes
  (`/v1/finance/reconciliation/import` and `/attach-files`) so the server keeps its own copy; the
  `import_csv` and `attach_import_files` reconciliation actions, which only record a link to a
  file the PC copied, answer 400.
- **Every request is checked** against the account's current roles: a route answers only roles
  that open one of its screens (403 otherwise), and a change needs Make changes. Routes the server does not offer answer 404, and
  a method a route does not offer answers 405.
- **Every saved change is audited** in the same transaction, with the signed-in person, the
  server time, the route (for example `PUT /v1/customers/{entity_id}`) and the record path
  (`/v1/customers/<id>`). If the audit entry cannot be written, nothing is saved (503). Reads are
  not audited, and record contents are not copied into the audit history.
- **Company Profile** can be read by business roles and setup administrators; only setup
  administrators can change it.
- **Documents** live in the folder registered with `--document-folder`, and the PCs reach its
  files through the API ([Document files](#document-files)), including the Part Builder, PO
  Builder, Job Builder and Employee Registry file lists, Shop Board PDFs, Finance attachments
  and the Document Inbox. Confirmed folder moves also run on the host. Document Folder
  on a PC only finds the folder the server PC set up
  (including a share mapped straight to it, such as `Z:\`) and remembers where it is; it can't
  set one up, rename it or mark another folder (`PUT /v1/settings/document-root` answers 405).
  Document Inbox needs the four screens it files into (Contact Registry, Part Builder, PO
  Builder and Job Builder), so Shop Floor doesn't get it.
- **Shop-wide settings need Users & Permissions:** Session Timeout, To Do Settings, Margin Colors,
  the CPI update (and its automatic quarterly check) and Folder Cleanup with its monthly
  reminder. Other roles get 403. Business roles and setup-only administrators can read
  the idle timeout (`GET /v1/settings/timeout`),
  which the desktop reads at sign-in to lock an idle session; Schedule users read the To Do
  settings, and Crystal Ball and Quote Builder read the CPI figures (`GET /v1/settings/cpi`).
  The CPI update records the signed-in person, not a name typed on the PC.
- **Backups belong to the server's setup administrators:** In Qt, **Database & Backups**
  shows the read-only connection to everyone. Setup administrators can create database-only
  snapshots (`POST /v1/backups/snapshots`) and use Backup Settings on SQLite (`/v1/backups/policy`)
  or Backup Status on PostgreSQL (`/v1/backups/status`, `/v1/backups/retry`). Browse and restore
  snapshots on the server PC; listing and `/v1/backups/restore` are not served to remote desktops.
  **Users & Permissions** uses `/v1/auth` accounts and roles on a server, not the local
  employee-number sign-in routes under `/v1/access` (see
  [Server account setup and recovery](#server-account-setup-and-recovery)).
- **Unsaved drafts stay on each PC,** in a separate folder for each server workspace and
  account (`Server drafts` in the Open ERP settings folder, `%APPDATA%\Open ERP`).
- Routes the Qt screens do not use are not served: adding PO lines to a plan in one step
  (`POST /v1/material-plans/add-order-lines`), supplier credit status
  (`/v1/expenses/purchases/{id}/credit-status`), the accounts-payable report
  (`GET /v1/finance/accounts-payable`), changing the Metrology lookup lists
  (`PUT /v1/metrology/lookup-lists`) and the unchecked time-session save
  (`PUT /v1/time-sessions/{id}`).

The client uses `erp_api.client.ApiClient`. In server mode, the sign-in, setup, schedule, board,
job-certificate and file routes make their own checks. The other business routes are served only
when listed in `erp_api/server_routes.py` (`SERVER_ROUTES`, with the screens allowed to call
each); the rest answer 404. A route a price-free screen can reach must also say what a role
without prices may see (`NO_PRICE_VIEWS`, even when nothing is hidden), or the server refuses to
start. If an answer no longer matches its view, that role gets a 500 error instead of the
unblanked answer.
Server Schedule, Shop Board, company-profile, SQLite backup-policy and shared business-route
writes commit in the same transaction as their audit entries. The API rolls back the edit if the
actor no longer has access or the audit write fails. Retention cleanup starts only after the
policy commits.
Server-requested snapshots are staged on the host. The server rechecks the administrator
session and inserts the audit entry before publishing the file or folder. If the rename
fails, the entry is rolled back; if the audit commit fails, the server withdraws the snapshot
before any SQLite mirroring or pruning runs. This compensates for reported failures; it is
not a crash-atomic transaction across the database and filesystem. Host-scheduled PostgreSQL
backups remain outside the API audit history.

**Scheduled backup status and Retry** (`backup-status` in the server's `/health` features)
are setup-administrator routes, not part of the local bearer-token API. With no
[monitoring configuration](../../docs/linux-server-install.md#optional-backup-status-and-retry)
both jobs are disabled. `GET /v1/backups/status` returns `local` and `offsite`, each with
`state` (`disabled`, `verified`, `missed`, `failed`, `queued`, `running`, `retrying` or
`unavailable`), `last_attempt` and `last_verified` (timestamps with offsets or null), and
`can_retry`. It does not return logs, paths or credentials.

`POST /v1/backups/retry` accepts e.g.
`{"destination":"local","expected_attempt":null,"confirm_pause":true}`. Echo the last
attempt from GET, including null if none. Only `local` requires confirmation of the API
pause; `offsite` requests the separately enabled verified-only copy. Stale, duplicate,
unconfirmed or unavailable retries return 409. The server rechecks authorization and
commits `setup.backup_retry.request` before signalling the fixed job, since that job can
stop the API. The audit records **a request**, even if signalling fails. HTTP 202
`{"destination":"local","state":"queued"}` does not mean success; check status again.

### Server Health

**Server Health** (`server-monitoring` in the server's `/health` features;
[monitoring.py](./src/erp_api/monitoring.py), [ADR 0031](../../docs/adr/0031-replaceable-monitoring-provider.md))
is a setup-administrator route. `GET /v1/monitoring/health` returns `checked_at`, `source`,
`tiles` (each `key`, `title`, `status`, `summary`, `detail`, `time_label`, `time`) and `alerts`
(`name`, `severity`, `summary`, `since`). Tile keys, in order: `service`, `database`, `backups`,
`load`, `network`, `alerts`, `disk`, `certificates`, `devices`. A status is `ok`, `attention`, `problem`,
`not_set_up`, `unavailable` or `info`; one check that fails becomes `unavailable` and the
others still answer. It returns no paths, logs or credentials. Load (CPU, memory, CPU
temperature, uptime), network (5-minute traffic over physical cards, errors in the last hour)
and alerts come from the
provider named by `OPEN_ERP_MONITORING` (`none` by default, `prometheus`, or a package under the
`open_erp.monitoring_providers` entry-point group); see the
[install guide](../../docs/linux-server-install.md#server-health-and-prometheus). A provider's
`Reading` needs only CPU and memory: without temperature or boot time the load tile leaves them
out, and without network figures the network tile says not set up. The `network` tile is new in
0.5.1; clients render whatever tiles arrive, so the API contract stays 2.
Sessions record `last_seen_at` at most once a minute while in use; one silent for 5 minutes
counts as not responding.

### Server Updates

`server-updates` in `/health` advertises three private-server **setup administrator**
routes, independent of Prometheus. The [Linux watcher and helper](../../docs/linux-server-install.md#optional-server-updates)
are opt-in. The API never runs Git or takes a command, URL or path from the desktop.

- `GET /v1/server-updates` reads local status without contacting GitHub: `state`, `message`,
  `installed`, `available`, `commit` and `updated_at` (timestamp with offset). The last
  four can be null. States are `unconfigured`, `idle`, `checking`, `current`, `ready`,
  `manual`, `installing`, `installed` and `failed`. A ready offer expires after 30 minutes.
- `POST /v1/server-updates/check` asks the installed helper to check for a server update.
  The 0.5.3 helper follows the Downloads **Latest** flag, not the Windows release list.
  `202 {"state":"checking"}` means poll GET for the result, not that a release is available.
- `POST /v1/server-updates/install` takes the reviewed `version` and `commit` (40 lowercase
  hex characters) from `ready`, plus `"confirm_pause":true`. Stale or changed offers, missing
  confirmation, unavailable paired backups or other active sessions block installation.
  `202 {"state":"queued","version":"<version>"}` means sign back in later and check GET.

Admission closes before the session count. Under the same write lock used to insert a
session, the server rechecks the setup administrator, records `setup.server_update.request`
and revokes the approving session. Only then does it signal the independent service. The
audit records a request even if signalling fails; a lost reply is not a reason to resubmit.
New sign-ins receive 503 during the pause. Unclaimed requests expire after two minutes;
the service maintains its own pause across the API restart. Only the helper can report
`installed`, after verifying a new paired backup, switching to the pinned tag and checking HTTPS.

### Phone certificate at the saw

A Shop Floor, Office or Admin account on a phone can attach a material certificate to a job
without touching the inspection workbook:

1. Sign in, then scan the traveler (`lookup-traveler`) and the material tag
   (`lookup-certificate`) and review what the server returns.
2. Save (`POST /v1/job-certificates`). The server parses both scans again and repeats every
   check inside the write: the traveler is current, the tag is registered, the material is not
   finished, the PDF exists and its sha256 still matches, and the certificate has not changed since
   the phone reviewed it (`certificate_version`). The link, the actor, the time and the checks that
   passed are saved with the `job_certificate.attach` audit entry in one transaction; if the
   audit write fails or the role was removed, nothing is saved.

Attaching does not complete the saw operation, change the traveler or job, or change inventory.
Each job holds one certificate for now: attaching the same certificate again is a harmless `200`,
and a different one is refused. Quality Builder reads the link and puts the tag into **Scan Material
Tag**, exactly as a desktop scan would; **Use Tag** then writes it into the workbook on the desktop.
The phone and the desktop scanner differ only in where the scan happens. Correcting or removing a
link is not built yet. A certificate with a link cannot be deleted.

Failures return `{"error": <kind>, "message": ...}`:

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `invalid` | The scan is not a traveler or certificate QR code, or a field is missing. |
| 404 | `not_found` | No such traveler, or the tag is not in the material library. |
| 409 | `not_current` | The traveler, PO line or part build changed; review the job again. |
| 409 | `unavailable` | The certificate is marked Used / Finished. |
| 409 | `document` | The certificate PDF is missing, changed or outside the document folder. |
| 409 | `stale` | The certificate was edited after the phone reviewed it; scan again. |
| 409 | `already_attached` | The job already has a different certificate; the reply includes `certificate_link`. |
| 503 | `unavailable` | The database or document folder could not be reached. |

### Document files

`erp_api.files` serves the document folder itself, so no PC needs a network share
([ADR 0029](../../docs/adr/0029-api-serves-document-files.md)). A file is named by its path
inside the folder, with `/` between folders, such as
`100 CUSTOMERS/EX - Example/PARTS/P-1/REV A/DRAWINGS/P-1.pdf`. The local API answers the same
routes for its one person, without role checks or audit; the desktop uses them in both modes
through `ApiClient` (`list_files`, `file_info`, `download_file`, `add_file`, `replace_file`,
`make_folder`, `move_file`, `delete_file`, `record_folder`, `plan_record_folder_move`,
`move_record_folder`), with a 120-second timeout.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/files/list?path=` | A folder's files and folders (`name`, `kind`, `size`, `modified`); empty `path` is the top. Hidden housekeeping files and areas the role can't read are left out. |
| GET | `/v1/files/info?path=` | One file or folder, with the file's `sha256`. |
| GET | `/v1/files/content?path=` | Download. `ETag` and `X-Content-SHA256` give the version; the client checks it. |
| POST | `/v1/files/content?path=` | Add a file; the body is its bytes (`X-Content-SHA256` optional, checked). `201`, or `200` when the same content is already in that folder. A taken name gets `-02`, `-03`; `path` in the reply is where it went. |
| PUT | `/v1/files/content?path=` | Send back a changed file. `If-Match` must hold the `sha256` that was downloaded (428 without it). The old version goes to the recycle area (`recycled`). |
| POST | `/v1/files/folder` | Make a folder (`{"path"}`) and any missing parents; `201`, or `200` if it was there. |
| POST | `/v1/files/move` | Rename or move a file or folder (`{"path", "to"}`). Nothing is replaced; the top folders can't be moved. |
| DELETE | `/v1/files?path=` | Move a file or folder to the recycle area. The top folders can't be deleted. |
| GET | `/v1/files/record-folder?record_type=&record_id=` | Where a saved contact, part build, PO, job, employee or Sales customer (`customer`, `part_build`, `purchase_order`, `job`, `employee`, `sales_customer`) keeps its files, or `path: null` if it has no folder yet. Creates nothing. |
| POST | `/v1/files/record-folder` | Make that folder where Open ERP files the record (`{"record_type", "record_id"}`); `201`, or `200` if it existed. |
| GET | `/v1/files/sales-notes?record_id=` | Download the customer's saved `Customer Contact Notes.docx` bytes or a prefilled Word template, with `X-Content-SHA256`. Does not file the export. |
| GET | `/v1/files/record-folder/move?record_type=&record_id=` | After saving a contact, part build, PO or job, get the proposed move (`record_type`, `record_id`, `root_id`, `version`, `path`, `to`). Returns `null` if there is no folder, it already matches or the target is occupied. |
| POST | `/v1/files/record-folder/move` | After confirmation, return the entire proposal unchanged. Returns the new `path`. If the proposal is stale (`409`), refresh before asking again. |
| POST | `/v1/files/part-drawings` | Before Save As, send `source_id` and the proposed `customer`, `part_number`, `revision`. Checks the destination and lists the original build's drawings, including subfolders, with `path` and `sha256`. No build or folder is created. |
| POST | `/v1/files/part-drawings/copy` | After saving, send one drawing's `path` and the new `build_id`, with the listed `sha256` in `If-Match`. Copies into `DRAWINGS` on the host. Returns the actual saved path (`201` added, `200` reused); `412` if the source changed. |
| GET | `/v1/files/inbox` | List files under `900 INBOX`, including subfolders. Each entry includes the workspace `path` and `sha256`. |
| POST | `/v1/files/inbox/file` | Copy `{"path", "record_type", "record_id"}` on the host. `If-Match` names the listed version. Returns the actual saved path (`201` added, `200` reused). Keeps the inbox original. |
| POST | `/v1/files/inbox/recycle` | After confirmation, send `{"path", "filed_path"}` and the same `If-Match`. Recycle the original only if it and the filed copy outside the inbox still match. |

- **Sales** requires `sales-documents` in `/health`. Use the customer ID and `sales_customer`
  for the folder, not the general `customer` type. The host looks for `.open-erp-id` tags
  directly under `Sales`, refuses duplicate matches and never adopts untagged folders by
  name. If only a legacy tagged folder is found beside SQLite or in `000 DATABASE`, transfer
  it before filing or exporting. `ApiClient.sales_notes_copy` verifies the download and
  requires an unused `.docx` destination.
- **Record folder moves** require `record-folder-moves` in `/health`. The host derives both
  paths from the saved record and its existing link. It checks the root, record version,
  folder tag, free destination, manage access throughout the source and write access at
  the destination. Shop Floor cannot move job folders. The host records `file.move` for
  both paths and updates registered descendant folders and Material Recall workbook links
  in one transaction. If declined, send nothing; the saved record keeps its existing folder.
- **Part Builder > Save As** with **Copy manufacturing drawings** requires `part-drawings`
  in `/health` and Part Builder access. Call `ApiClient.part_drawings_to_copy` before
  creating the new build. If it fails, stop. Then call `copy_part_drawing` per drawing;
  a failed copy does not undo the saved build or the other copies.
- **Folder Cleanup** requires `folder-cleanup` in `/health`. On a server only a role with Users & Permissions
  may use it (others get `403`). Send the scan's `version` back unchanged. It covers the
  workspace root, folder, part, deletion and entire tree, including files beyond the preview.
  The host rechecks eligibility and contents before each change. On `409`, refresh and review
  again. Blocked deletions have a blank `version` and allow no changes. Successful changes
  are audited.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/files/cleanup` | Folders of deleted or missing part builds: `path`, `part_id`, `eligible`, `status`, `reason`, `deleted_at`, `version`, `file_count`, `size` and up to 100 `contents` paths. |
| POST | `/v1/files/cleanup/delete` | Permanently delete an eligible folder (`{"path", "part_id", "deleted_at", "version"}` as listed). |
| POST | `/v1/files/cleanup/rename` | Flag a listed orphan `ORPHANED - ...` (`{"path", "part_id", "version"}`); returns the new `path`. |
| POST | `/v1/files/cleanup/rebuild` | Requires `folder-cleanup-rebuild` in `/health`. Send one orphan's `path`, `part_id`, `version` plus matching `part_number` and `revision` (empty for `NO REV`). Creates a blank part for the folder's customer, reuses a tagged ID and returns `part_id` and the restored `path`. |
| GET, PUT | `/v1/files/cleanup/reminder` | Whether this month's reminder is `due`; `PUT` acknowledges it (`204`). |

- **Document Inbox** requires `document-inbox` in `/health` features. On a server the three
  inbox routes require Contact Registry, Part Builder, PO Builder and Job Builder, as well as
  access to the actual file locations. `ApiClient.inbox_files` lists the selection versions;
  `add_to_inbox` uses the normal upload route. `file_from_inbox` accepts `part_build`,
  `purchase_order`, `job` or `customer`, not an arbitrary destination path. It uses `DRAWINGS`,
  `PROGRAMS` or `INSPECTION PLAN` where appropriate. Use `recycle_inbox_file` with the saved
  result, not a generic delete: failed or changed files must stay in the inbox.
- **Finance attachments** use the normal upload route. `ApiClient.file_receipt` files receipts,
  credit memos and bank evidence under `300 FINANCE/RECEIPTS/<year>`; `file_payment_document`
  files payment PDFs and images under `300 FINANCE/PAYMENTS/<year>` or checks an existing
  link. Save the returned path, not the PC's filename. Upload and record save are separate:
  a stale edit leaves the uploaded file available for retry.
- **Areas.** On a server, every path belongs to an area (`area_for`), and each area names the
  screens that may read it, write it (add, send back, make folders) or manage it (rename, move,
  delete). A role may do what one of its screens may. Customer drawings are written only by
  Part Builder; other part files (programs, inspection plans, job files) also by Quality Builder
  and Job Builder; quotes, orders, invoices and pricing by their own screens. Material and
  calibration certificates are read-only here (their screens check and record each file); a
  `Labels` folder under `200 MATERIAL CERTS` holds material tags, which Material Library writes.
  Finance, Employees and Sales folders open only to their screens. `800 TEMPLATES` is read by every
  role and changed only by roles with Users & Permissions. Anything else counts as office files.
- **Without Prices**, both the screen granting access and the file area must allow price-free use.
  The server filters listings and packet sources and refuses direct access to restricted files,
  including pricing analyses, orders, invoices and tool build sheets (which can include costs).
  Keep sensitive uploads out of shared areas such as drawings: the server checks the location,
  not the contents of a PDF.
- **Sealed.** The `000 DATABASE` folder, the workspace database's own folder (or, when it sits
  at the top, its backups and drafts beside it) and SQLite files (`.db`, `.sqlite`, `.sqlite3` and
  their `-wal`, `-shm`, `-journal` files) are never listed or served.
- **Audit.** Each change (`file.add`, `file.replace`, `file.make_folder`, `file.move`,
  `file.delete`) is recorded as the signed-in person in the same transaction; if the record
  can't be written, nothing changes (503). Downloads are recorded (`file.download`) only for
  finance, employee and Sales files, including Sales template exports.
- **Recycle.** Deleted and replaced files go to the folder's hidden
  `.open-erp-recycle/<date>/<time>-<id>/`, with a small record of where they came from, who and
  why. Days past 90 are emptied after later deletes and replacements. Putting a file back is done
  by hand.
- **Uploads** arrive as hidden `.open-erp-copy-` files in the folder and are published under
  their name only when complete; leftovers older than a day are removed. Files are limited to
  500 MB (413 `too_large`).

Failures return `{"error": <kind>, "message": ...}`:

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `invalid` | A path that leaves the folder (`..`, a drive or a leading `/`) or an invalid name. |
| 400 | `damaged` | The upload's bytes don't match its `X-Content-SHA256`. |
| 403 | `forbidden` | The role can't use this area; the message names the area. |
| 403 | `sealed` | A database file or the database folder. |
| 403 | `layout` | Moving or deleting a top folder. |
| 404 | `not_found` | Nothing at that path, or a hidden housekeeping file. |
| 409 | `no_folder` | The workspace has no document folder set up. |
| 409 | `document` | The document folder refused the change (for example a record folder outside it). |
| 409 | `exists` | Something already has the folder or move's new name. |
| 409 | `inspection_job` | Send Back cannot replace an inspection job. Use the [inspection job routes](#inspection-jobs). |
| 409 | `inspection_plan` | Send Back cannot replace a reusable plan. Use the [inspection plan routes](#inspection-plans). |
| 412 | `changed` | The stored file changed since download or an inbox copy no longer matches the selection. The reply's `sha256` is the current version. Nothing was replaced or recycled. |
| 413 | `too_large` | Over 500 MB. |
| 428 | `version_required` | Send Back, inbox filing or inbox recycling without a valid `If-Match`. |
| 503 | `unavailable` | The folder can't be reached, or the change could not be recorded. |

### Inspection jobs

Both local and server workspaces expose `/v1/inspection-jobs` (`inspection-jobs` in
`/health` features). Clients exchange JSON, not Excel files. A job contains `path` (relative
to the document folder, using `/`), `sha256`, `line_id` (PO line ID, component job ID or `""`
for an unlinked job), `workbook` (`plan`, `batch`, `parts`, `measurements`, `documents`) and
`note`. Use `/v1/files/list` to browse and `/v1/files/info` to check a version without
reading the workbook. A plan template is not a job.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/inspection-jobs?path=...` | Read the saved job without changing it. |
| POST | `/v1/inspection-jobs/open` | Send `path`. Open the job, adding the first matching saved plan if the job is waiting and the caller can write it. |
| POST | `/v1/inspection-jobs/find` | Send `po_id` and `line_id`, or a traveler `scan`. Returns `{"job": ...}` or `{"job": null}` if not prepared. Like open, may add a plan. |
| POST | `/v1/inspection-jobs/prepare` | Same input as find. Prepare or update the job after confirmation (`201`). A job awaiting a plan can still record material and counts. |
| POST | `/v1/inspection-jobs/sync` | Send `job_id` after saving a traveler. Returns `jobs` (parent first, then components), `ready` and `note`. Check each result; earlier workbooks are not rolled back if a later one fails. |
| PUT | `/v1/inspection-jobs` | Send `path`, `workbook` and optionally `expected_sha256`. To attach material, include `certificate_id` and `certificate_version` (the selected record's `updated_at`). The host checks the record and PDF. |
| POST | `/v1/inspection-jobs/linked-counts` | Send `part_build_id`, `customer`, `part_number`, `revision`, `po_number` and `line_id`. Returns `path`, `line_id`, `sha256` and `counts`, or `null` without a link. A mismatched customer, part or revision is refused. |
| PUT | `/v1/inspection-jobs/counts` | Send `path`, `expected_sha256`, `counts` (`parts_cut`, `finished_pieces`, each nullable) and optionally `line_id` to check the link. Preserves inspection results. |

Both PUTs return `path`, the new `sha256` and `note`. A stale `expected_sha256` returns
`409 changed`: reload and review rather than retrying blindly. Counts require the version.
Without it, a whole-job save is last-writer-wins (used for routine measurements); a different
batch is always refused. A full save also updates Material Recall for a linked library
certificate. A warning in `note` means the job was saved but the index needs rebuilding.

On a server the file area's permissions apply. Reading needs file access; open, find,
prepare and whole-job saves also need Quality Builder. Either Quality Builder or Master
Schedule can use the counts routes; either of those or Job Builder can sync. Changes are
audited as `inspection_job.plan`, `.prepare`, `.sync`, `.save` or `.counts`.

### Inspection plans

Local and server workspaces advertise `inspection-plans` in `/health`. On a server all five
routes require Quality Builder and the relevant file permissions. A part is identified by
`build_id` or `customer`, `part_number` and `revision`. Paths use `/` relative to the
workspace document folder, **including** `plan.inspection_pdf` and each characteristic's
`image`. In contrast, [job JSON](#inspection-jobs) keeps the workbook-relative links used
in Excel. Resolve those against the job's folder before requesting files.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/inspection-plans?path=...` | Read a reusable plan, not a job workbook. |
| POST | `/v1/inspection-plans/part` | Send the part. Find its standard plan in the revision folder or legacy `INSPECTION PLAN` folder. If absent, return a blank plan with its intended `path`, `sha256: null` and available customer PDF paths in `drawings`. |
| PUT | `/v1/inspection-plans` | Send `plan`. For an update include `path` and `expected_sha256`. Without a version the file must be new. For Save As send only `plan` and a new `.xlsx` filename in `name`, not a path. |
| POST | `/v1/inspection-plans/drawing` | Send the part and a PDF `path` in its `DRAWINGS` folder. Returns `path` and `existing` for a `BALLOONED` working copy. Set `new_copy: true` to copy again rather than select the existing one. No overwrite. |
| POST | `/v1/inspection-plans/images` | Send `stock: true` with optional `method` and `description` for the shared library, or `stock: false` and the part for custom images. Returns `folder`, `images`, `suggested` and `can_upload`. |

Plan reads and saves return `path`, `sha256`, `plan`, `drawings`, `filled` and `problems`.
A stale version or create-only collision returns `409 changed`; reload or choose a new name.
Only the standard `inspection_plan_<REVISION>.xlsx` fills waiting jobs. `filled` lists updated
job paths; `problems` lists individual failures, not a failed plan save. Jobs with measurements
or an existing plan are left alone. Server audit actions are `inspection_plan.save`,
`inspection_plan.drawing`, `inspection_plan.seed_images` and `inspection_job.plan` per filled job.

Use the file routes for verified downloads and uploads. Put an uploaded working PDF in the
revision folder and custom images in its `INSPECTION PLAN` folder. Stock images are under
`800 TEMPLATES/INSPECTION IMAGES`; on a server only a role with Users & Permissions may upload there.

### Generated documents

`erp_api.generated` makes the documents Open ERP prints and files them in the document folder,
so no PC writes there ([ADR 0029](../../docs/adr/0029-api-serves-document-files.md), phase 3).
`ApiClient` uses `generate_*` to file documents and `*_pdf`, `inspection_report_pdfs` or
`packing_labels_files` to save unfiled copies on this PC. On a server, each route needs its
screen, including its Prices requirement, even for `?file=false`. Each filed file is recorded
as `file.generate`.

- **Filing.** The reply lists each filed file (`path`, `sha256`, `size`, and `recycled` when it
  replaced one). If a name is taken the answer is `409` `exists` with the `paths`. `?replace=true`
  replaces them, and the old files go to the recycle area.
- **Save on this PC only.** `?file=false` returns the document itself and files nothing. Packing
  labels come back as a ZIP laid out as they would be filed. The desktop offers this only when
  the document folder can't be used.

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/v1/generated/quote` | A quote PDF from the quote in the body, in the customer's `QUOTES/<year>`. Quote Builder. |
| POST | `/v1/generated/material-plan` | A cut sheet (`{"plan"}`), in `400 PRODUCTION/MATERIAL PLANS`. Material Planner. |
| POST | `/v1/generated/tool-build-sheet` | Tool build sheets (`{"assemblies", "include_cost"}`), in `400 PRODUCTION/TOOL BUILD SHEETS`. Tooling Library. |
| POST | `/v1/generated/material-label` | A saved certificate's tag (`{"certificate_id", "updated_at"}`) as a 300-DPI PNG in a `Labels` folder beside its PDF. Refused (`400`) if the certificate changed since `updated_at`, or (`409`) if its PDF is missing or changed. The same tag again returns the label already filed; a changed one is a new version (`-02`...). Material Library. Servers that have it list `material-labels` in `/health` `features`. |
| POST | `/v1/generated/invoice` | A saved invoice's PDF (`{"invoice_id"}`), in the customer's `INVOICES/<year>`. Invoicing. |
| POST | `/v1/generated/pricing-analysis` | A part's pricing analysis (`{"customer", "part_number", "revision", "year", "proposed", "adjusted"}`), worked out from the saved records, as a dated PDF and JSON pair in the revision's `PRICING ANALYSIS` folder. Each save is a new pair (`-02`...), never a replacement. Crystal Ball; servers list `crystal-ball-reports` in `/health` `features`. |
| POST | `/v1/generated/stock-label` | A 62 x 25 mm stock label (`{"customer", "part_number", "revision", "year", "average"}`) as a ZIP with its PDF and 300-DPI PNG. Nothing is filed. Crystal Ball. |
| POST | `/v1/generated/packing-labels` | The labels PDF and its `Label NNN.png` folder, which is replaced as a whole. Invoicing. |
| POST | `/v1/generated/inspection-reports` | Full and summary PDFs together, or just the batch asset list, beside the saved job workbook. Requires Quality Builder and `inspection-reports` in `/health` `features`. |
| POST | `/v1/generated/traveler` | A saved job's traveler (`{"job_id", "reviewed_version"}`), in the job folder. Refused while it is out of sync with its PO, or if the records changed since `reviewed_version`. Job Builder, which the shop floor role has too. |
| POST | `/v1/generated/shop-board/sources` | Lists a card's saved PDFs, even without a traveler. Requires Master Schedule and `shop-board-documents` in `/health` `features`. Generates nothing. |
| POST | `/v1/generated/traveler-packet/sources` | The saved PDFs a traveler packet can hold: `documents` (`path`, `sha256`, `category`, `include`, `copies`) and `warnings`. |
| POST | `/v1/generated/traveler-packet` | Combines the chosen `documents` (`path`, `sha256`) into `<part> TRAVELER PACKET.pdf` in the job's `DOCUMENT PACKETS` folder. |
| POST | `/v1/generated/invoice-packet/sources` | The same for a saved invoice (`{"invoice_id"}`), including its labels PDF and invoice PDF. Invoicing. |
| POST | `/v1/generated/invoice-packet` | Combines them into a new version in `INVOICES/<year>/DOCUMENT PACKETS/<number> - <invoice ID>` (`-02`, `-03` after the first). It never replaces one. |
| GET | `/v1/generated/invoice-packets?invoice_id=` | The invoice's saved packets, newest first (`path`, `size`, `modified`). |

**Inspection reports.** Send the [inspection job](#inspection-jobs) `path` and `expected_sha256`
from Results. Set `asset_list_only: true` for just the asset list. The host reads the job once
for both reports, checks the version again before publishing, and files both or neither.
`409 changed` means refresh and review the job, not retry with `replace=true`. The `201` reply
includes `files` and `warnings` (calibration gaps also printed in the full report). Only
readable PDFs in `400 QUALITY/CALIBRATION CERTIFICATES` may be attached. An unreadable
source job cannot be bypassed with Save As. When only filing fails, `?file=false` returns the
asset PDF or a ZIP with the full and summary PDFs in that order, followed by `warnings.json`
if there are gaps. `ApiClient.inspection_report_pdfs` returns those notes, not a third file.

**Shop Board.** `ApiClient.shop_board_documents(card)` sends a `BoardDocumentKey`:
`purchase_order_id`, `line_id`, `customer`, `order_reference`, `part_number`, `revision`,
`part_build_id`, `job_id`, `root_line_id` and `is_component_job`. The host looks up the open
line or component and compares the key before gathering from the saved row. `409 changed`
means refresh the board. The reply uses the packet sources format but lists each readable
path separately. `include: false` marks other or unmatched PO documents, not shortcut targets.
Qt downloads through `/v1/files/content` and checks the copy against the listed `sha256`.

For a packet, the server gathers the documents again as it combines, and takes only gathered
files whose `sha256` hasn't changed (`400` otherwise). On a server, files the role can't read
are left out of the list, with a warning. Traveler packets assembled without Prices go in
`DOCUMENT PACKETS/SHOP FLOOR` so the person can reopen them without seeing or overwriting
ordinary packets, which may include quotes and order attachments.

### Version compatibility

Clients and the server share a **contract number** (`erp_api.compatibility.CONTRACT`, now 2),
like a drawing revision. Raise it only when requests, fields or rules change in a way the
other side can't handle; screen-only changes, math done in the client and server-only fixes
keep it. Prefer additions that clients look for in `/health` `features`: those keep the
number. `OLDEST_CLIENT_CONTRACT` is the oldest client contract the server still serves.
Contract 2 (several roles per account, editable roles) is also the oldest served: older desktops
are told to update. Product versions need not match: Windows 0.6.0 and 0.6.1, Linux 0.5.3 and
0.6.1 and the Android app all use contract 2.

- `GET /v1/compatibility` is open before sign-in and returns `api_version`, `contract` and
  `oldest_client_contract`. Servers without it (0.4.8 and older) count as contract 1.
  The Qt chooser also uses this route to filter desktop updates without credentials.
  If no server can be checked, it offers only the current desktop contract.
- Every request carries `X-Open-ERP-Contract: <n>` (missing means 1). Any other route answers
  a mismatch with `426` and `detail` `{"error": "client-too-old" or "server-too-old",
  "message", "contract", "oldest_client_contract"}`, naming the side to update; a header that
  isn't a number gets `400`. Clients should call `/v1/compatibility` before sending a password.
- A client whose **contract** is too new may still attempt sign-in with `X-Open-ERP-Release: <app version>`
  (one to four dotted numbers). The server checks the password first (a wrong one gets `401`
  and counts toward the sign-in limit), notes the release and account for setup
  administrators, then answers `426` without a session. Without a valid release header the
  sign-in is refused but not noted; a too-old client is refused before the password check.
- `tests/test_api_contract.py` records every route's fields in `tests/api_contract.json`. When
  it fails, decide whether the change needs a new contract number (or a `/health` feature),
  then record it again by running the test with `OPEN_ERP_UPDATE_CONTRACT_SNAPSHOT=1`.

## Endpoints (version 1, pilot)

Business requests need `Authorization: Bearer <token>`; in server mode, login and the
certificate-authority download are the only endpoints open before sign-in (with
`/v1/compatibility`; see [Version compatibility](#version-compatibility)). Requests with any
`Host` other than `127.0.0.1` or `localhost` are
refused by default. Money is sent as decimal strings, for example `"168.00"`.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/compatibility` | Open before sign-in and exempt from the contract check. Returns `api_version`, `contract` and `oldest_client_contract`. |
| POST | `/v1/auth/login` | In server mode, exchanges a username/password for an eight-hour bearer session. An optional `device` (the PC name, up to 64 characters) is shown in Connected Devices. A client with too new a contract gets `426` after the password check; see [Version compatibility](#version-compatibility). |
| GET | `/v1/connection/certificate-authority` | Server mode, open before sign-in. Returns `certificate_authority`: the shop's public certificate authority (PEM, the certificate only), read on each request from `OPEN_ERP_CA_CERTIFICATE` (default `/etc/open-erp/tls/shop-ca.crt`); `503` if it can't be read. A connection code carries its SHA-256 fingerprint. |
| GET | `/v1/auth/me` | Returns the account and session identity, including `roles` (`role_id` and `name`, in name order; empty without a business role), their combined `permissions`, the linked `employee_id` and `employee_name` (or `null`), and the screens served for the roles in `modules`. |
| GET | `/v1/pilot/schedule` | Returns `show_prices` and `rows`; only registered in server mode. A host-granted role is required. Shop Floor responses omit `quoted_price` and `po_unit_price` entirely. |
| GET | `/v1/master-schedule/rows` | Role-protected schedule data. Shop Floor receives no prices, invoice details, or comments. |
| GET, POST, PUT, DELETE | `/v1/shop-board/*` | Role-protected Board reads, progress, routing, station, and machine operations. Shop Floor responses omit prices, invoice details, and comments. |
| POST | `/v1/job-certificates/lookup-traveler` | Server mode, any business role. Body `{"scan": "OPEN-ERP:TRAVELER:<id>"}`. Checks the traveler is current and returns the job, part, quantity and any certificate already attached. |
| POST | `/v1/job-certificates/lookup-certificate` | Server mode, any business role. Body `{"scan": "OPEN-ERP:CERT:<uuid>"}`. Runs the Quality Builder checks (registered, material available, PDF present and unchanged) and returns the certificate details plus its `certificate_version`. |
| POST | `/v1/job-certificates` | Server mode, any business role. Body `traveler_scan`, `certificate_scan`, `certificate_version`. Repeats every check, then saves one audited link (`job_certificate.attach`). `201` when created, `200` when the same certificate was already attached. |
| GET | `/v1/job-certificates/by-record/{record_id}` | Server and local mode. Returns `certificate_link` (or `null`) for an inspection record: the PO line id, or the job id for a component job. Quality Builder reads this. |
| GET | `/v1/material-certificates/{id}/uses` | Server and local mode; on a server, roles that use Material Planner (Shop Floor gets `403`). Material Recall: `uses` has one row per job that used the certificate, with `sources` (`Inspection` for a Quality Builder workbook, `Saw scan`, `Planned` for a saved plan line), PO, customer, part, revision, quantity, date, `detail`, `possible` (the job named a PDF that several material lines share) and the folder-relative `workbook_path`. `404` for an unknown certificate. |
| PUT | `/v1/inspection-certificate-links` | Server and local mode; roles that use Quality Builder. Record which certificate a job workbook names: `workbook_path` (relative to the document folder), `certificate_id`, `record_id`, `po_number`, `customer`, `part_number`, `revision`, `quantity`, `inspection_date`. Replaces that job's row; `204`. A full inspection job save already records the link. |
| POST | `/v1/inspection-certificate-links/rebuild` | Server and local mode; roles that use Material Planner. Reads every job workbook in the API host's document folder and returns `workbooks`, `linked`, `possible`, `unmatched`, `unreadable_count` and `unreadable` (paths, shortened when long). Keeps rows for workbooks it can't see or read. Servers with these routes list `material-recall` in `/health` `features`. |
| PUT | `/v1/master-schedule/rows/{line_id}/comment` | Office or Admin only. |
| PUT | `/v1/master-schedule/rows/{line_id}/manual-status` | Office or Admin only. |
| POST | `/v1/master-schedule/close` | Office or Admin only; closes confirmed eligible lines. |
| POST | `/v1/master-schedule/rows/{line_id}/reopen` | Office or Admin only. |
| POST | `/v1/auth/logout` | Revokes the current user session. |
| GET, POST | `/v1/auth/accounts` | Administrator only. List accounts (with each one's `roles`, `employee_name` and `employee_number`) or create one with `username`, `password`, optional `employee_id` and optional `is_admin` (defaults to false). |
| PUT | `/v1/auth/accounts/{id}/active` | Administrator only. Set `{"active": false}` or `{"active": true}`. Disabling the last active administrator returns 409. |
| POST | `/v1/auth/accounts/{id}/reset-password` | Administrator only. Set a new `password` and revoke the account's existing sessions. A role holder's needs `confirm_password` from an owner-level administrator (409 without it, 403 if not owner-level or wrong). |
| PUT | `/v1/auth/accounts/{id}/roles` | Owner-level administrator only, with `confirm_password`. `roles` is a list of role ids (empty removes them all; 400 for a role that no longer exists); giving any needs a new `password` for that account. Signs the account out. 409 for your own account; 403 for a wrong confirmation; 429 after too many wrong ones. |
| GET | `/v1/auth/roles` | Administrator only. The shared roles: `role_id`, `name` and `permissions`. |
| PUT | `/v1/auth/roles` | Owner-level administrator only, with `confirm_password`. Replaces the role list (`roles`). 409 if it drops a role someone holds or leaves you without Users & Permissions; 400 for blank or repeated names. Signs out the holders of each changed role. |
| PUT | `/v1/auth/accounts/{id}/employee` | Owner-level administrator only, with `confirm_password`. Links the account to an active employee (`employee_id`, or null to unlink) and signs out its other sessions. Returns the employee's name. |
| GET | `/v1/auth/sessions` | Administrator only. Lists active sessions with account, start, expiry, current-session details, and (when recorded) `device`, `address`, `release` and `last_seen_at`; never returns bearer tokens. |
| DELETE | `/v1/auth/sessions/{id}` | Administrator only. Revokes another active session; revoking the current administrator session returns 409. |
| GET | `/v1/auth/audit` | Administrator only. Returns the latest 100 account, company-profile, backup-policy, backup-snapshot, session, Master Schedule, Shop Board and shared business-route changes with server-recorded UTC times and actor identity. Passwords, bearer tokens, company-profile contents, comment contents and other record contents are never recorded; shared business-route entries name the route and the record path. Trusted-host operations have a `trusted_host` actor rather than a user identity. |
| GET | `/v1/auth/newer-clients` | Setup administrator only; servers list `newer-clients` in `/health` `features`. Newer app releases the server refused after a right password, newest first: `release`, `contract`, `username`, `attempts`, `last_seen`. Leaves out contracts the server now accepts and releases at or below the newest skipped one. |
| POST | `/v1/auth/newer-clients/skip` | Setup administrator only. `{"release": "0.5.0"}` hides that release and older ones for every administrator (`400` if it isn't one to four dotted numbers); a later release is listed again. Recorded in the audit history as `setup.newer_client.skip`. |
| GET | `/health` | Confirms the API is running and reports `api_version` and `features`. Older v1 servers omit `features`: the desktop uses single-line invoice checks and requires a server update for batch previews and version-checked Finance saves. |
| GET | `/v1/workspace` | Returns the stable workspace UUID, backend, and API version. |
| GET | `/v1/setup/documents` | Server pilot administrator only. Reports whether the host can find the shared folder, without returning its full path. |
| POST | `/v1/workspace/prepare` | Runs workspace schema preparation on the API host. The local desktop supplies its host callback; standalone API hosts must configure one. |
| GET, PUT | `/v1/settings/{company,todo,timeout,document-root,cpi}` | Shared settings; document root changes compare the previous ID and name. In server mode any business role or setup administrator can read `company` and `timeout`; only setup administrators can change `company`. Schedule users read `todo`, the screens that use them read `document-root` and `cpi`, and only a role with Users & Permissions changes `timeout`, `todo` and `cpi`. `PUT /v1/settings/document-root` is not served. |
| PUT | `/v1/settings/margin-limits` | Save quote margin thresholds. Admin role only in server mode. |
| POST | `/v1/settings/cpi/check` | Claim a CPI check before fetching data. Admin role only in server mode. |
| GET, PUT | `/v1/access` | Local API only. Desktop employee-number sign-in: roles, each employee's roles and personal changes. Saves use the desktop's rules, including keeping one administrator while sign-in is on. Server accounts get their business roles on the trusted host or from an owner-level administrator instead. |
| GET | `/v1/quote-history` | Price history by `part_number`. |
| GET | `/v1/jobs/{job_id}/purchased-requirements` | Purchased components for traveler packets. |
| GET, POST | `/v1/master-schedule/blankets/{po_id}/closeout` | Load or commit a reviewed closeout, including jobs and travelers. |
| GET | `/v1/master-schedule/blankets/{po_id}/closeout/preview` | Prepare the closeout for review. |
| GET | `/v1/master-schedule/blankets/temporary-traveler` | Temporary traveler data by `key`, without creating jobs. |
| GET, PUT, POST | `/v1/documents/*` | Inbox, job and calibration lookups, folder links, moves, reminders and cleanup checks. In server mode the cleanup reminder and cleanup routes are Admin role only, and calibration lookups are not served. |
| GET, POST, PUT, DELETE | `/v1/files/*` | The document folder's files, by each area's role rules; see [Document files](#document-files). Servers that have them list `files` in `/health` `features`. |
| GET, POST | `/v1/generated/*` | Make and file quotes, cut sheets, tool build sheets, invoices, packing labels, travelers, inspection reports, asset lists and document packets; see [Generated documents](#generated-documents). Servers that have them list `generated-documents` in `/health` `features`. |
| GET, PUT | `/v1/backups/policy` | Host backup settings and retention. Setup administrator only in server mode. |
| GET | `/v1/backups/status` | Scheduled paired backup and off-site copy results. Server setup administrators only. |
| GET | `/v1/monitoring/health` | Server Health: nine status tiles and firing alerts. Server setup administrators only; see [Server Health](#server-health). |
| GET | `/v1/server-updates` | Server setup administrators only. Read [Server Updates](#server-updates) status. |
| POST | `/v1/server-updates/check` | Server setup administrators only. Request a published release check (202). |
| POST | `/v1/server-updates/install` | Server setup administrators only. Approve the reviewed release and sign out (202). |
| POST | `/v1/backups/retry` | Request a retry of a failed or missed job (202). Server setup administrators only. |
| GET, POST | `/v1/backups/snapshots` | List or create host snapshots. In server mode setup administrators can create one; listing is not served. |
| POST | `/v1/backups/restore` | Restore a host JSON export to a new database. Rejects unsupported manifest modules, unknown tables, malformed records and incomplete required table groups. Not served in server mode; restore on the server PC. |
| GET, POST | `/v1/agent/target`, `/v1/agent/read` | Verify the database and resolve permitted assistant queries and action targets. |
| GET | `/v1/invoices/status` | Invoice payment status. Optional query: `as_of=YYYY-MM-DD`, `number=<invoice number>`, `open_only=true`. |
| GET | `/v1/invoices` | Invoice summaries used by Invoicing. |
| GET | `/v1/invoices/next-number` | Assigns the next number for `customer_code`; optionally pass `invoice_date=YYYY-MM-DD`. |
| GET | `/v1/invoices/invoiced-quantity` | Returns the quantity invoiced for `line_id`; optionally exclude `exclude_invoice_id`. |
| POST | `/v1/invoices/invoiced-quantities` | Returns totals keyed by `line_ids`, including zero for unbilled lines. Pass `exclude_invoice_id` when editing; request fresh totals before saving. |
| POST | `/v1/invoices/payments` | Records a payment for the selected invoices. 409 `conflict` if a payment changed since it was displayed. |
| GET | `/v1/invoices/{id}` | One invoice and its frozen lines; 404 when it does not exist. |
| GET | `/v1/invoices/{id}/closeout-rows` | Printed blanket closeout history for an invoice. |
| GET | `/v1/invoices/{id}/deletion-check` | Lists deletion blockers, the current save time, and whether the invoice is a blanket closeout. |
| DELETE | `/v1/invoices/{id}` | Requires `expected_updated_at` and `confirmed_unissued_and_unshipped=true`. Rechecks blockers and takes a recovery snapshot before deletion. Returns 503 `backup_failed` without deleting if the snapshot fails. |
| POST | `/v1/invoices` | Creates an invoice and assigns server-side IDs. |
| POST | `/v1/invoices/{id}/checked` | Edit an existing invoice with `{invoice, baseline}`. `baseline` is the complete invoice originally opened, including lines and payment details. Returns 409 `stale` without writing if changed or deleted. A paid correction requires `allow_paid=true`, which does not bypass the baseline check. |
| PUT | `/v1/invoices/{id}` | Legacy save without a baseline check. 409 `paid` if the invoice is paid and `allow_paid` is not set; 400 `invalid` for validation errors. |
| PUT | `/v1/invoices/{id}/paid-date` | Sets or clears the payment date. 409 `stale` if another user changed the payment; 404 if the invoice does not exist. |
| GET | `/v1/master-schedule/rows` | Complete Master Schedule row snapshot, including closed lines and component jobs. |
| GET | `/v1/shop-board` | Stages, cards and machines. With `include_rows=true`, also returns the complete role-filtered schedule used for the cards, including closed lines. If board loading fails, the desktop can still show the schedule alone. |
| PUT | `/v1/master-schedule/rows/{line_id}/comment` | Saves a schedule-line comment. |
| PUT | `/v1/master-schedule/rows/{line_id}/manual-status` | Sets `manual_status` to `BLANKET` on an eligible Standard line or `""` for automatic. Requires the displayed `expected` manual status; 409 `stale` if it changed or the line was closed, put on cancellation hold, or cancelled. |
| POST | `/v1/master-schedule/close` | Closes one or more confirmed `line_ids`. Rechecks eligibility inside the write transaction; 409 `stale` closes none if any line is no longer eligible. |
| POST | `/v1/master-schedule/rows/{line_id}/reopen` | Reopens one closed PO line; 409 `stale` if it was removed or is already open. |
| GET | `/v1/part-builds` | Part Builder summaries. Optional `include_obsolete` filter. |
| GET | `/v1/part-builds/{id}` | One part build, including operation steps, expenses and assembly links. |
| POST | `/v1/part-builds` | Creates a part build; rejects duplicate customer/part/revision identities. |
| PUT | `/v1/part-builds/{id}` | Saves a part build; 409 `stale` if it changed after it was opened, or was deleted after it was opened (it is not recreated). |
| PUT | `/v1/part-builds/{id}/status` | Marks a part Active/Obsolete; requires its expected edit version. |
| GET | `/v1/part-builds/{id}/deletion-check` | Checks database and inspection-folder references and returns the edit version to confirm. 404 if the part no longer exists; 409 `invalid` with the reason if its document folder can't be checked. |
| DELETE | `/v1/part-builds/{id}` | Requires `expected_version` (blank is accepted for legacy records); rechecks references, creates a recovery snapshot and deletes the Part Build and owned database rows. Returns 404 if the part no longer exists, 409 if it changed, is in use or its document folder can't be checked, 503 `backup_failed` if the PostgreSQL lock or snapshot fails, or 503 `not_deleted` with the reason for other database failures such as a SQLite snapshot error. Document files are kept. |
| GET | `/v1/part-builder/operation-rates` | Shop rate and ordered operation-rate settings. |
| PUT | `/v1/part-builder/operation-rates` | Saves shop-wide operation-rate settings. |
| GET | `/v1/part-builder/work-centers` | Work-center choices used by Part Builder. |
| GET | `/v1/customers` | Contact Registry list. Optional query: `customers_only`, `suppliers_only`, `active_only` (`true`/`false`). |
| GET | `/v1/customers/{id}` | One contact with its people; 404 when it does not exist. |
| GET | `/v1/customers/lookup?name=` | Case-insensitive customer lookup, including historical names. |
| GET | `/v1/customers/for-record` | Resolves a customer linked to a supported record using `table`, `record_id` and optional `name`. |
| POST | `/v1/customers` | Creates a contact; returns it with its new ID and `updated_at`. |
| PUT | `/v1/customers/{id}` | Saves a contact. 409 `stale` when someone else changed it since `updated_at`; resend with `overwrite=true` to replace their changes. 400 `invalid` for validation errors. |
| DELETE | `/v1/customers/{id}` | Deletes a contact; 409 `in_use` with per-table `usage` counts when records still link to it. |
| GET | `/v1/employees/choices` | Employee picker choices (ID, name, employee number, active) for Quote Builder and Time Tracker; optionally include inactive employees. |
| GET | `/v1/employees` | Full employee profiles for Employee Registry; optional `include_inactive`. Contains pay and personal details. |
| GET | `/v1/employees/{id}` | One employee profile; 404 when it does not exist. |
| PUT | `/v1/employees/{id}` | Creates or saves an employee and returns its new `updated_at`. 409 `stale` if someone else saved it since `updated_at`; resend with `overwrite=true` to replace their changes. 400 `invalid` for validation errors. |
| GET | `/v1/time-sessions` | Work sessions for `employee_id` overlapping `first` to `last` (`YYYY-MM-DD`). |
| GET | `/v1/time-sessions/{id}` | One work session; 404 when it does not exist. |
| PUT | `/v1/time-sessions/{id}` | Creates or saves a work session. 400 `invalid` for bad times or an overlap found before saving; 409 `conflict` if the database's overlap guard refuses a concurrent save. |
| DELETE | `/v1/time-sessions/{id}` | Deletes a work session; 404 if it no longer exists. |
| GET | `/v1/quotes` | Quote summaries for Quote Builder. |
| GET | `/v1/quotes/{id}` | One quote with its tiers, service operations and priced lines. |
| POST | `/v1/quotes` | Creates a quote and assigns server-side IDs. |
| PUT | `/v1/quotes/{id}` | Saves a quote; 409 `stale` if it changed after it was opened, 400 for duplicate customer/quote-number identities. |
| GET | `/v1/quotes/line-price` | Historical line price by customer, part, revision and quantity. |
| GET | `/v1/quotes/latest-for-part` | Latest customer quote with a matching staged part and cost snapshot. |
| GET | `/v1/quotes/settings` | Rounding, closing-message, default-salesperson and sales-contact settings. |
| PUT | `/v1/quotes/settings` | Saves rounding and closing-message settings. |
| PUT | `/v1/quotes/sales-contact` | Saves the quote PDF sales-contact details. |
| GET | `/v1/quotes/follow-ups` | Lists sent quote follow-ups for Master Schedule's Quotes tab and calendar, with salesperson and distinct parts in quote-line order. |
| GET/PUT/DELETE | `/v1/quotes/{id}/follow-up` | Reads, saves or clears a quote's follow-up status and dates. |
| POST | `/v1/quotes/{id}/follow-up/sent` | Starts a quote's follow-up clock when its PDF is generated. |
| GET | `/v1/purchase-orders` | PO Builder summaries. Optional `exclude_fully_closed` and `exclude_blankets` filters. |
| GET | `/v1/purchase-orders/newest` | Newest PO ID, with optional `exclude_prefix`, `exclude_blankets` and `exclude_fully_closed` filters. |
| GET | `/v1/purchase-orders/{id}` | One PO and its lines; 404 when it does not exist. |
| POST | `/v1/purchase-orders` | Creates a PO and assigns server-side IDs and Release number. |
| POST | `/v1/purchase-orders/{id}/checked` | Edit an existing PO with `{order, baseline}`. `baseline` is the complete order originally opened, including lines. Checks and writes in one transaction; returns 409 `stale` without writing if changed or deleted. |
| PUT | `/v1/purchase-orders/{id}` | Legacy save of a PO and its lines without a baseline check. |
| POST | `/v1/purchase-orders/line-usage` | Checks whether PO lines are already used by Jobs or Invoices. |
| GET | `/v1/purchase-orders/closed-line-ids` | Lists PO lines closed in Master Schedule. |
| GET | `/v1/purchase-orders/{id}/deletion-check` | Lists records blocking deletion and returns the PO's current save time. |
| DELETE | `/v1/purchase-orders/{id}` | Deletes an unused PO and its dependent shop records after verifying `expected_updated_at` and creating a recovery snapshot. Requires an action body with `confirmation: "DELETE"`. Returns the snapshot path and kept folder. PostgreSQL returns 503 `backup_failed` without deleting anything if the snapshot cannot be made. |
| GET | `/v1/purchase-orders/{id}/lines/{line_id}/date-changes` | Returns the PO line's due-date history. |
| POST | `/v1/purchase-orders/{id}/lines/{line_id}/date-changes` | Records a new due date with the expected `old_date`, employee attribution, and supporting filenames. The job and traveler keep their existing dates for review. |
| POST | `/v1/purchase-orders/{id}/date-changes` | Reschedules several lines of one PO together: `lines` is a list of `{line_id, change}` using the single-line body. All eligible lines change or none do; cancelled or on-hold lines are skipped and returned as `skipped_line_ids` (400 if every line is). |
| GET | `/v1/purchase-orders/{id}/lines/{line_id}/quantity-changes` | Returns the PO line's quantity-change history, newest first. |
| POST | `/v1/purchase-orders/{id}/quantity-changes` | Changes the ordered quantity of several lines of one PO together: `lines` is a list of `{line_id, change}` with `old_quantity`, `new_quantity`, employee attribution and supporting filenames. All lines change or none do (400 `invalid`); unit prices are kept, and quantities cannot drop below shipped or invoiced amounts or break blanket/release limits. |
| POST | `/v1/purchase-orders/{id}/lines/{line_id}/cancellation` | Requires `expected_updated_at` and a JSON body containing `action` with `confirmation: "CANCEL"`, plus an optional `documents` list of filenames already filed with the PO. A linked job, shop activity, material plan, or invoice puts the line on hold. Send `finalize=true` with the current version and a new action after reviewing those records. |
| GET | `/v1/purchase-orders/{id}/actions` | Audit history, newest first. Available even after a PO is deleted. |
| GET | `/v1/job-review/orders` | Lists open production POs, including billed blanket closeouts. |
| GET | `/v1/job-review/orders/{po_id}` | Returns the production PO and its saved/out-of-sync line IDs. Optional `target_id` resolves a PO line or a saved component job to its parent line. |
| POST | `/v1/job-review/orders/{po_id}/batch-preview` | Returns one current production PO and an ordered `lines` list of create, update, PDF-only or skip decisions. Eligible lines carry a source version for execution. Does not save travelers or write PDFs. |
| POST | `/v1/job-review/orders/{po_id}/lines/{line_id}/preview` | Returns the reviewed line, saved traveler choices, and an unsaved job tree. Carries component date/receipt overrides and an optional selected traveler ID. Returns an opaque `version` for saving or refreshing the preview. |
| POST | `/v1/job-review/orders/{po_id}/lines/{line_id}/save` | Creates or updates the reviewed job tree in one transaction. Requires `reviewed_version`; rejects stale reviews and cancellation holds. |
| PUT | `/v1/job-review/orders/{po_id}/lines/{line_id}/build-link` | Repairs a missing or mismatched part-build link using `build_id` and `reviewed_version`. Does not update the saved traveler. |
| GET | `/v1/metrology/tools` | Lists inspection tools. |
| GET | `/v1/metrology/tools/by-tag` | Finds a tool by its current asset tag or legacy alias. |
| POST | `/v1/metrology/tools` | Creates a tool and assigns its server-side asset tag. |
| GET/PUT | `/v1/metrology/tools/{tool_id}` | Reads or saves a tool; saves include stale-edit protection. |
| GET | `/v1/metrology/tag-settings` | Reads shared tag settings. |
| GET | `/v1/metrology/tag-settings/preview` | Previews the next tag for an optional category. |
| PUT | `/v1/metrology/tag-settings/prefix` | Changes the prefix with stale-edit protection. |
| GET/PUT | `/v1/metrology/type-codes` | Lists or changes category type codes. |
| GET/PUT | `/v1/metrology/lookup-lists` | Reads or saves shared categories and manufacturers. |
| POST | `/v1/metrology/retag-legacy` | Retags reviewed legacy inventory while keeping the previous tag as an alias. |
| GET/POST | `/v1/metrology/tools/{tool_id}/calibrations` | Lists or records calibration history; an optional PDF is uploaded to the API host. |
| GET | `/v1/metrology/calibrations/{event_id}` | Reads one calibration event. |
| PUT | `/v1/metrology/calibrations/{event_id}/certificate` | Attaches the first certificate to a calibration event. |
| GET | `/v1/metrology/asset-options`, `/inspection-methods` | Quality Builder's Metrology asset and method lookups. |
| POST | `/v1/metrology/asset-evidence` | Returns calibration and tag evidence for a tool. |
| GET | `/v1/metrology/same-asset` | Checks whether two asset references identify the same tool. |
| GET | `/v1/material-plans` | Lists saved Material Planner plans. |
| GET | `/v1/material-plans/{plan_id}` | Reads a saved plan and its lines. |
| PUT/DELETE | `/v1/material-plans/{plan_id}` | Saves or deletes a plan. |
| GET | `/v1/material-plans/material-suggestions` | Lists previously assigned materials. |
| GET | `/v1/material-plans/remembered-material` | Reads the material last assigned to a part/revision. |
| GET | `/v1/material-plans/purchase-orders/{order_id}/lines` | Builds plan lines from the PO's open lines and Part Builder stock. |
| POST | `/v1/material-plans/add-order-lines` | Adds selected PO lines to a saved plan, creating it if needed. |
| GET | `/v1/tooling/items`, `/assemblies`, `/usage` | Lists the Tooling Library catalog, assemblies and item usage. |
| PUT/DELETE | `/v1/tooling/items/{id}` | Saves or deletes a catalog item; deletion refuses items still used by assemblies. |
| PUT/DELETE | `/v1/tooling/assemblies/{id}` | Saves or deletes a tool assembly. |
| GET | `/v1/tooling/machines`, `/machines/by-name` | Lists shared machines or resolves current and former names. |
| GET/POST/PUT/DELETE | `/v1/tooling/types`, `/series` | Reads or manages custom item types and series. Types are renamed or removed at `/types/{name}` (names may contain `/`); series renames send `item_type`, `old_name` and `new_name` in the body, and removals pass `item_type` and `name` as query values. |
| GET/PUT/DELETE | `/v1/tooling/churn-profiles` | Lists, saves or deletes reusable tooling-wear profiles. |
| POST | `/v1/tooling/fusion-import/preview`, `/apply` | Previews or applies a parsed Fusion library on the API host. |
| GET | `/v1/crystal-ball/parts` | Loads Crystal Ball parts, PO history, stock and stored yearly history. |
| PUT | `/v1/crystal-ball/part-info`, `/stock`, `/history` | Saves part info, stock counts and yearly history. |
| DELETE | `/v1/crystal-ball/history` | Deletes a stored yearly history entry. |
| GET | `/v1/crystal-ball/revision-usage`, `/pricing-analysis`, `/margin-limits` | Loads revision dependencies, pricing analysis and shared margin thresholds. |
| GET | `/v1/crystal-ball/stock` | Lists hand-counted shelf stock and count dates for Job Builder and Master Schedule. |
| GET | `/v1/crystal-ball/stock-label-settings` | Loads the shop color/monochrome settings for desktop-generated stock labels. |
| POST | `/v1/crystal-ball/pricing-folder` | Prepares the Part Builder folder on the API host for a locally generated pricing report. |
| POST | `/v1/crystal-ball/revisions/combine` | Takes a host-side recovery snapshot, then atomically combines revisions across modules. |
| GET/PUT | `/v1/expenses/purchases` | Lists or saves expenses, bills, and supplier credits with their lines and allocations; monetary values use decimal strings. |
| GET | `/v1/expenses/purchases/{id}`, `/v1/expenses/purchases/{id}/credit-status` | Loads a purchase or reads saved credit application, bank match, and remaining totals. |
| POST | `/v1/expenses/purchases/duplicate-references` | Checks for other purchases with the same supplier and reference. |
| GET/PUT | `/v1/expenses/references/{kind}` | Lists or saves suppliers/payees or categories. |
| GET / POST | `/v1/expenses/supplier-choices`, `/v1/expenses/supplier-choices/resolve` | Lists active expense and Contact Registry suppliers, or resolves a selection into an accounting payee. |
| GET | `/v1/finance/data`, `/v1/finance/accounts-payable` | Loads Finance report data and accounts-payable aging. |
| GET/PUT | `/v1/finance/scenarios` | Lists scenarios. Load by ID and send back the scenario's `updated_at` when editing (empty for a new scenario). PUT returns `id` and the new `updated_at`; 409 `stale` leaves the scenario and its budgets and adjustments unchanged. |
| GET/PUT | `/v1/finance/tax-report`, `/v1/finance/tax-mapping` | Loads the accountant-preparation report or saves an expense-category mapping. |
| POST | `/v1/finance/reconciliation/action` | Executes an allowlisted reconciliation-store read or write operation. |
| POST | `/v1/finance/reconciliation/import`, `/v1/finance/reconciliation/attach-files` | Uploads bank originals for API-host import or attachment; verified files are stored in the API host's configured Document Folder. |
| GET | `/v1/finance/document-root` | Legacy desktop folder lookup. Qt uses the file routes instead for attachments and interactive reports. |
| GET | `/v1/finance/ledger/report-accounts`, `/v1/finance/ledger/report`, `/v1/finance/ledger/accounts` | Reads ledger report context, report rows, or the chart of accounts. |
| POST | `/v1/finance/ledger/journals`, `/v1/finance/ledger/journals/{id}/reverse` | Posts balanced manual journals or creates reversing entries. |
| GET/POST | `/v1/finance/ledger/cash-postings` | Previews source postings or posts them with a matching preview signature. |
| GET/POST | `/v1/finance/ledger/opening-accounts`, `/v1/finance/ledger/opening-balances` | Lists/adds opening-balance accounts, or reads/confirms balances. Confirmation requires the signature from `POST /v1/finance/ledger/opening-balances/preview`. |
| GET/POST | `/v1/finance/ledger/periods/{year}/{month}`, `/v1/finance/ledger/periods/{year}/{month}/close`, `/v1/finance/ledger/periods/{starts}/reopen` | Checks month-end readiness, closes against a reviewed snapshot, or reopens with a current lock token and an audit reason. |

Both PO actions require `employee_id`, `employee_name`, `reason`, and `confirmation`.
The desktop supplies the employee from sign-in; direct API callers supply the attribution
in the request. The shared API token authenticates the client, not the individual employee.
Cancellation stops new work but retains the original quantities, jobs, shipments and
invoices. It records only the unshipped, unbilled balance as cancelled. Cancel a Release
line rather than its parent Blanket commitment; the original issued release quantities
remain in the blanket history.

Each invoice status lists the total, due date, paid date, `outstanding`, `days_overdue` and
`aging` (`Paid`, `Not Due`, `1-30 Days`, `31-60 Days`, `61-90 Days`, `90+ Days` or
`Due Date Unknown`). The rules live in `invoicing.status`, so Finance and the API give the
same answer.

The API turns off the interactive `/docs` page and the OpenAPI schema.

Open ERP starts the local API and runs its screens through it by default, both from a source
checkout (including F5 in VS Code) and in installed builds from 0.3.0. Set `OPEN_ERP_API=0`
before launching to fall back to direct local database access; `OPEN_ERP_API=1` forces the API.

On Windows, a transient failure to accept a connection no longer stops the local API from
listening. If the desktop still cannot connect, check `%APPDATA%\Open ERP\logs\open-erp.log`.
The error distinguishes a refused connection from a timeout; a timeout can also mean the
database is busy or slow to reach.

For a source checkout in PowerShell, to compare against direct access:

```powershell
$env:OPEN_ERP_API = "0"
.\.venv\Scripts\python.exe -m master_front_end
```

Screens moved to the API so far:

- **Master Schedule:** schedule rows, comments, manual status, single and bulk line closures,
  and reopening use the API. Record Payment loads invoices and saves payments through the same
  API as Invoice Builder. Shop Board cards, route review, production progress, history, work-center
  setup and machine capacity also use the API. The Quotes tab and quote calendar use it to list
  sent quotes and edit follow-up dates and status. Blanket stock displays and temporary traveler
  stock lookups use Crystal Ball's API store. Salesperson visibility is still filtered by the
  screen, not enforced by the pilot's shared token. Blanket previews, closeout saves and linked
  record lookups use the API. The Qt board gets its PDFs through the API; follow-up notes stay local.
- **Part Builder:** part search, open, create, edit, status changes, assembly-component lookups and
  operation rates use the API. Deletion reference checks and recovery snapshots also use the API;
  the API host must be able to access the configured document root to scan inspection folders.
  Reusable Tooling Churn profiles and catalog price lookups also use the API. The Manufacturing
  Drawings list, Save As drawing copies and folder moves use the [file routes](#document-files).
- **Quote Builder:** quote list/open/create/edit, quote tiers and lines, stale-edit checks,
  historical pricing lookups, rounding and PDF-message settings, and follow-up records use the
  API. Salesperson choices come from the employee picker endpoint, and **Employee Registry...**
  edits employees through the API.
  PDF generation, quote/follow-up notes and document-folder operations remain local to the desktop.
- **Employee Registry:** list, open and save (including the "changed by someone else" prompt)
  through `erp_api.client.RemoteEmployeeRegistryStore`. Employee Files use the
  [file routes](#document-files).
  These endpoints return pay and personal details, and the API has no per-user permissions yet:
  restrict them before any multi-user use.
- **Time Tracker:** employee choices and work-session list/open/save/delete use the API. The
  own-time-only lock for signed-in non-administrators is still enforced by the screen only.
- **Contact Registry:** list, open, save (including the "changed by someone else" prompt) and
  delete (including the in-use refusal), through `erp_api.client.RemoteCustomerStore`. Contact
  folder lookup and confirmed moves use the [file routes](#document-files).
- **Sales:** Qt uses `RemoteCustomerStore` for the customer list and the [file routes](#document-files)
  for the tagged folder, editable files and Word copies. Only legacy Tk uses database-adjacent files.
- **PO Builder:** list, open, create, edit, check line usage, record quantity changes, due-date
  changes and cancellations, and delete (including blocker and recovery-snapshot checks) use the API.
  Part Builder lookups and exact historical Quote line-price lookups also use the API.
  Qt uses the [file routes](#document-files) for Customer Documents and supporting files.
  It requests the saved PO's folder, uploads each attachment once and sends the returned
  basenames in `documents` for each affected line. Uploads and the line change are separate:
  a refused line change does not undo uploads. The API handles confirmed folder moves.
  PostgreSQL deletion requires
  [backup configuration on the API host](../../docs/postgresql-server.md#4-set-up-server-side-backups).
- **Job Builder:** production PO search, saved job/traveler review, component previews, build
  relinking, and Create/Update Traveler use the API. Shelf stock counts are read and updated
  through Crystal Ball's API store. Print checks and packet data use the API, and Job Documents
  use the [file routes](#document-files). Traveler saves and blanket closeouts synchronize
  [inspection jobs](#inspection-jobs) on the API host, including component jobs.
- **Shop Board:** board reads, route review, production progress, history, work-center setup and
  machine capacity use the API. Production mutations revalidate current server-side board state;
  linked cut and finished counts use the inspection job routes. Qt uses the
  [Shop Board sources route](#generated-documents) for drawings, travelers and other card PDFs.
- **Invoicing:** list, open, create, edit, quantity checks, invoice numbering, closeout history,
  payment-date changes, payment recording and recovery-protected deletion use the API. The
  screen also uses API-backed PO and customer stores. Exact Quote line prices, latest-Quote
  cost snapshots, Part Build fallback
  pricing, operation rates and rounding settings also use the API. Traveler scans use API-backed
  lookups to verify the current traveler and PO line. Qt uses the [file routes](#document-files)
  for payment attachments and [generated documents](#generated-documents) for invoices,
  labels and document packets.

- **To Do:** PO, invoice and quote reminders use the API's schedule and quote follow-up reads.
  Shared reminder settings use the API; hiding reminders for today stays local.
- **Backups:** SQLite snapshots and retention run on the API host. PostgreSQL uses server
  backups and manual dumps, not the desktop schedule.
- **Documents:** the record file lists, Document Inbox, Folder Cleanup and confirmed
  record-folder moves use the [file routes](#document-files). Opening a folder in the PC's
  file manager still requires a locally accessible folder.

- **Material Library:** list, open, register and metadata saves (with the "changed by
  someone else" check) use the API through `erp_api.client.RemoteCertificateStore`. The supplier
  picker uses the API-backed contact store. New PDFs are uploaded to the host, which deduplicates
  them by content hash and copies them into `200 MATERIAL CERTS` (50 MB limit). A PDF already in
  that folder is sent as a relative path plus sha256 and registered in place; a hash mismatch
  means the desktop and API host are not using the same document folder; a PC that can't see the
  folder sends the PDF's contents. **New Material Line** sends the shared certificate's stored
  path and sha256, reading nothing on the PC. The Qt client opens certificate PDFs as downloaded
  copies (`/v1/files/content`) and prints labels through `/v1/generated/material-label`, so no
  certificate action needs the document folder on the PC. Material Planner uses the API-backed
  certificate store when API mode is enabled.
  Certificate records include `material_class` and `material_subclass`. A metadata PUT that
  omits both preserves the stored choices; send two empty strings to clear them.
  `GET /v1/material-classes` returns a map from class names to lists of subclass names.
  `POST /v1/material-classes` takes `action` (`add`, `rename` or `remove`), `name`, optional
  `parent` for subclasses and `new_name` for renames. It returns the updated map. Renames
  update linked certificates and their edit versions atomically; only unused choices can be removed.

- **Material Planner:** saved plans, remembered materials, PO line imports and certificate lookups
  use the API. Part Builder stock reads also use API-backed builds. Cut-sheet PDFs are generated
  locally.

- **Tooling Library:** catalog items, assemblies, type/series settings and reusable churn profiles
  use the API through `RemoteToolingStore`; Part Builder's profile picker uses the same store.
  Supplier choices come from the API-backed Contact Registry. Fusion files are read locally before
  the parsed import is previewed/applied on the API host; build-sheet PDFs remain local.

- **Crystal Ball:** part history, stock and part-info edits, yearly history, pricing analysis and
  revision usage use `RemoteCrystalBallStore`. Combine / Set Revision creates its recovery snapshot
  on the API host and rewrites related module records in one transaction. The API files pricing
  reports (`/v1/generated/pricing-analysis`) and draws stock labels (`/v1/generated/stock-label`);
  the desktop keeps copies in Downloads and prints labels from there.

- **Expense Tracker:** `RemoteExpenseStore` handles entry and overview data, including bills,
  credit allocations and totals, duplicate references, supplier choices, and category management.
  Qt uses the [file routes](#document-files) for receipts and credit memos. CSV exports stay local.

- **Finance:** All six tabs share the API data source in API mode. Staff still need the desktop
  administrator permission to reopen a period. Like other privileged writes, direct local API
  access trusts the application token rather than authenticating the individual employee; keep
  that token restricted to trusted clients. On a server workspace the API checks the role itself
  and records the signed-in person (see
  [what the server workspace opens](#what-the-server-workspace-opens)). The API host stores
  bank originals and Qt bank evidence. Qt builds interactive reports in a local folder from
  a reconciliation snapshot and verified downloads, checking bank originals against their
  import hashes. Unavailable documents produce warnings, not a fallback to the PC's files.

- **Metrology:** inventory, asset-tag settings, shared lookup lists and calibration history use
  the API through `RemoteMetrologyStore`. Calibration PDFs upload to the API host; Qt's
  **View PDF** downloads a private copy through `/v1/files/content`.

- **Quality Builder:** `inspection_front_end.stores` holds the records Quality Builder reads. With
  the API on, the master shell swaps in the remote part-build, PO, certificate, customer and
  employee stores plus `RemoteProductionLookups` (`/v1/quality/...` PO lines, line versions and
  current travelers; `/v1/jobs/...`) and `RemoteMetrologyLookups` (`/v1/metrology/...` asset
  choices, inspection methods, calibration evidence on the measurement date and tag history).
  The Qt client uses [inspection jobs](#inspection-jobs) and [inspection plans](#inspection-plans)
  for workbooks, drawings and images. [Reports and asset lists](#generated-documents) are
  made on the API host; the PC does not need the workbook or the calibration PDFs.
  Metrology inventory lookups now work against PostgreSQL through the API.

`ApiError` is a `qms_common.database.DatabaseError`, so screens report an unreachable or
failing API with the same messages they use for database errors.

### PostgreSQL Schedule preview

With the local PostgreSQL pilot already running and its training schedule tables provisioned,
open just the read-only Schedule tab. Use the existing read-only database role and credential
stored in the OS vault. For the local training pilot:

```powershell
.\.venv\Scripts\python.exe -m erp_api.schedule_preview --port 55432 --database open_erp_schedule_stage --username schedule_reader --credential-id postgresql:local-dev-schedule-reader --part PART-100
```

The preview loads its rows over the loopback API, starts with closed lines visible, and does not
open a SQLite database. It does not expose edit actions or the other Master Schedule tabs.
Closing it stops its API, not PostgreSQL. The normal desktop launcher still uses SQLite.

## Testing on PostgreSQL

The tests in `packages/erp-api/tests` normally give each test a new SQLite file. To run the same
tests on PostgreSQL, set `OPEN_ERP_TEST_POSTGRESQL_BIN` to a PostgreSQL bin folder that holds
`initdb`, `pg_ctl`, `pg_dump` and `pg_restore`. The portable Windows zip works; no service,
installer or administrator rights are needed. For example, with the local pilot's copy:

```powershell
$env:OPEN_ERP_TEST_POSTGRESQL_BIN = "$env:LOCALAPPDATA\Open ERP Dev\postgres-pilot\postgresql-17.12\pgsql\bin"
.\.venv\Scripts\python.exe -m pytest packages\erp-api\tests -q
Remove-Item Env:\OPEN_ERP_TEST_POSTGRESQL_BIN
```

What the switch does:

- Starts one throwaway server for the run in pytest's temporary folder. It listens only on
  127.0.0.1 on a free port and trusts local logins, so never point it at real data.
- Builds a template database once with the server schema steps
  (`erp_api.server_migration.schema_steps()`), then gives every test its own fresh copy and drops
  it afterwards.
- Points `OPEN_ERP_POSTGRES_BACKUP_DIR` and `OPEN_ERP_PG_DUMP` at the test's temporary folder, so
  deletes that first take a `pg_dump` snapshot work as they do on the server.
- Stops the server and deletes its files when the run ends.

Tests marked `sqlite_only` check SQLite-file behaviour, such as the backup folder beside the
database, and are skipped with the switch on. On PostgreSQL the host manages backups (see
[Check the backups](../../docs/linux-server-install.md#14-check-the-backups)). Expect a run to take about four times
as long as on SQLite.

## Install

The desktop installs this package with the rest of Open ERP (see the root
[README's Getting started](../../README.md#getting-started)). A server installs it with the
locked list in [packaging/linux/server-requirements.txt](../../packaging/linux/server-requirements.txt),
following the [Linux server install guide](../../docs/linux-server-install.md#4-download-and-install-open-erp).
Do not install only this folder (`pip install -e .\packages\erp-api`): its other Open ERP
packages are listed by name, so pip would look for them on the public package index, where
unrelated packages share some of those names.
