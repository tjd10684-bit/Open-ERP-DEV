# PostgreSQL server setup for Open ERP (multi-user)

> **Status: private pilot only; not available for production.** The server-workspace picker,
> a restricted HTTPS API pilot and a database move command (section 6) exist, but live testing
> of the business screens, document migration, multi-client validation and deployment recovery
> are incomplete. SQLite remains supported for local
> workspaces (see [ADR 0023](./adr/0023-postgresql-multi-user-backend.md)). Validate this
> guide with a disposable workspace and a real restore before production use.

This is for the **server administrator** - the one-time setup of the machine that holds the
shared database. Day-to-day users connect to the HTTPS API from the workspace chooser's
**Private Server** tab; they do not need PostgreSQL credentials.

**Installing on the shop's Linux server?** Follow the step-by-step
[Linux server install guide](./linux-server-install.md). This page explains the pieces in
general terms.

## What this gives you

- Several people using Open ERP at the same time against one shared database.
- Server-managed scheduled backups, with point-in-time recovery as an option.
- One place to secure, back up, and restore the business data.

## What you need

- A dedicated, always-on machine on the shop's network (a modest PC is plenty for a small
  team; PostgreSQL is not the bottleneck at this scale).
- A supported 64-bit OS. The shop server will run Linux (Ubuntu Server 24.04 LTS with
  PostgreSQL 17); the [Linux server install guide](./linux-server-install.md) covers it step
  by step, including the systemd service and nightly backup timer. This page uses Windows
  paths in places, with notes where Linux differs.
- Administrator access to that machine.
- A fixed IP address or a stable hostname for the server, so clients can always find it.

See the [shop server hardware guide](./shop-server-hardware.md) for the reference build's
order-confirmed parts and first power-on checklist.

## Server network checklist

- [x] **LAN (in the shop):** Wire the server to the shop network and reserve a fixed local
  IP for its Ethernet adapter in the main Deco router's DHCP settings. Shop devices should
  reach the ERP application over the LAN without Tailscale. (Done 2026-12-25: a shop PC
  reached the API at the server's reserved address.)
- [x] **WAN (away from the shop):** Install Tailscale on the Linux server and on each
  approved remote phone or computer. Permit access to the ERP application only, not
  PostgreSQL or file shares. No router port forwarding or static public IP is needed.
  (Done 2026-12-27: on the server, the dev PC and a remote tester's PC, set up as in the
  [Linux guide](./linux-server-install.md#working-from-outside-the-shop-tailscale). Its
  [access rules](./linux-server-install.md#access-rules) let remote people reach port 8443
  only; the tester's PC reached Open ERP and was refused SSH.)
- [ ] Test the application from a phone on shop Wi-Fi, then from outside the shop with
  Wi-Fi disabled and Tailscale connected. (2026-12-27: a shop PC signed in through
  Tailscale, and a remote tester's PC from outside the shop; phones not tried yet.)

### First shop visit (before the server is installed)

- [ ] Check whether the shop X20 is plugged in and powered on. In the Deco app's network
  map, note whether it is missing, offline, or connected by Ethernet or Wi-Fi.
- [ ] Trace the existing shop cable. Confirm it starts at the main Deco's LAN port (or
  a switch connected to that port) and note which port it uses on the shop Netgear.
  Record the Netgear's model and check whether it is in Router or Access Point mode.
  Leave the working setup in place while checking.
- [ ] If the X20 is missing, try adding it to the mesh near the main Deco first. Once
  it shows up, test its Ethernet connection with a short known-good cable on the main
  Deco's LAN. Then, when a brief shop outage is OK, connect it to the existing shop run
  in place of the Netgear. Check that the app shows Ethernet and that a shop device can
  get online. Restore the Netgear if the test fails.
- [ ] Stand at the saw and check that a phone on shop Wi-Fi can load a page with cellular
  data turned off. This checks coverage, not ERP access; test the ERP after installation.
- [ ] If the existing run proves unreliable, check for clear line of sight between two
  outdoor mounting points before buying a wireless bridge.

### Planned shop network connections

The current network is Comcast router -> main Deco X20 (in Wi-Fi Router mode) -> shop
network. The main Deco should remain the only router assigning addresses to the ERP
network. Reserve the server's address in the Deco app after connecting it by Ethernet.

Use the existing Ethernet run between the buildings if it proves reliable. If it does not,
a paired outdoor point-to-point wireless bridge can replace that run without trenching:

```text
Main Deco LAN port -> PoE injector -> house bridge
                         ))) wireless link (((
Shop Deco X20 <- PoE injector <- shop bridge
```

Each bridge unit needs power at its end; use the bridge kit's included PoE injector if
powering it over Ethernet. The bridge is separate from the Deco mesh and is configured
with its own management tools. The shop X20 remains the shop Wi-Fi access point and is
managed in the Deco app. Prefer a wired connection from the shop bridge to the X20.

Only one device should provide DHCP and routing on this network. The shop's Netgear (an N600,
WNDR3400v3) was switched from Router to Access Point mode on 2026-12-24, so the main Deco now
assigns every address and shop devices share the house network. Its wired ports are 10/100.

Tailscale is for approved devices connecting from outside the shop. Shop devices use the
LAN directly. Keep PostgreSQL and file shares off the Tailscale access path; remote users
should reach the ERP application, which will enforce user permissions.

The API and PostgreSQL run on the server. Workstations connect to the API over verified
HTTPS; PostgreSQL stays on the server and is not exposed to workstations.

### Product references discussed

- [TP-Link Deco X20](https://www.tp-link.com/us/home-networking/deco/deco-x20/): the
  existing Deco mesh units, managed through the Deco app.
- [TP-Link EAP211-Bridge Kit](https://www.tp-link.com/us/business-networking/omada-wifi-outdoor-bridge/eap211-bridge-kit/v1/):
  a possible dedicated building-to-building link if the existing Ethernet run is unreliable.
  It is separate from the Deco mesh and includes passive PoE injectors.
- [TP-Link Deco X50-Outdoor](https://www.tp-link.com/us/home-networking/deco/deco-x50-outdoor/)
  and TP-Link's [wireless placement guidance](https://www.tp-link.com/tr/support/faq/3751/):
  considered for same-app management, but its recommended wireless distance is much shorter
  than the measured approximately 78 ft building separation; do not assume it will bridge
  that gap reliably.
- [Tailscale for Linux installation](https://tailscale.com/kb/1031/install-linux/) and
  [current plans and pricing](https://tailscale.com/pricing): used for approved remote
  devices since 2026-12-27, with no router port forwarding.

## 1. Install PostgreSQL

1. Download the current stable PostgreSQL installer for the server's OS from
   <https://www.postgresql.org/download/>.
2. Run it. Accept the default port **5432** unless it is already taken.
3. Set a strong password for the `postgres` superuser and store it somewhere safe. You will
   not use this account day to day - it is only for setup and administration.
4. Let the installer start the service and set it to start automatically on boot.

On Ubuntu there is no installer to download: install PostgreSQL 17 from the PostgreSQL
project's own package source, as in
[step 2 of the Linux guide](./linux-server-install.md#2-install-postgresql-17).

## 2. Create the Open ERP database and a restricted login

Do **not** let the application connect as the `postgres` superuser. Create a dedicated
database and a login that owns only that database.

Connect with `psql` as `postgres`, then create the restricted login and make it the database
owner. Open ERP runs its schema migrations as this role, so it must own the application
database (or be granted equivalent schema-creation rights):

```sql
CREATE USER open_erp_app WITH PASSWORD 'a-strong-random-password';
CREATE DATABASE open_erp OWNER open_erp_app;
```

`open_erp_app` is the account Open ERP uses. It owns only the `open_erp` database; keep the
`postgres` superuser for administration only. Use a unique random password and store it in a
password manager. The application stores it in the operating-system credential vault, not in
its JSON connection registry.

**Linux: sign in without a password (peer authentication).** A headless Linux server has no
unlocked credential vault after a restart, so use a Linux account whose name matches a
PostgreSQL login. PostgreSQL then trusts the operating system's account check on its local
socket, and no password is stored anywhere:

```bash
sudo adduser --system --group --home /var/lib/open-erp openerp
sudo -u postgres createuser openerp
sudo -u postgres createdb --owner openerp open_erp
```

Ubuntu's default `pg_hba.conf` already allows peer sign-in on the local socket
(`local all all peer`), so no edit is needed there. On other systems, allow that login on the
local socket only (above the general entries), then reload PostgreSQL:

```text
local   open_erp   openerp   peer
```

Run the API, `auth_admin` and backups as the `openerp` Linux account. Peer sign-in has been
checked with automated tests only; confirm it on the server before relying on it.

## 3. Restrict database access and prepare the API

1. Keep PostgreSQL listening only on the server (`listen_addresses = 'localhost'`) and
   configure `pg_hba.conf` for the host's local connection using appropriate authentication.
   Do not open port 5432 to workstations or the internet.
2. Save the PostgreSQL connection in the host OS account that will run the API. Use a
   disposable workspace for the pilot, not the live shop database:

   ```bash
   python -m erp_api.server_database save --peer --database open_erp --username openerp
   ```

   Without `--peer`, give `--host` and the command asks for the password. It signs in once
   first and saves nothing if the login cannot create tables or the database already holds
   tables from another program. `python -m erp_api.server_database show` lists the saved
   connections and marks the one in use.
3. Follow the [private HTTPS pilot instructions](../packages/erp-api/README.md#start-a-private-https-setup-pilot)
   to provision the initial administrator, configure a certificate trusted by clients, and
   bind the API only to the intended private interface. Restrict the API port with the
   firewall; do not disable certificate checks or expose the pilot publicly.

## 4. Set up server-side backups

Open ERP uses compressed `pg_dump` archives for both scheduled backups and PO deletion
snapshots. They contain one database, not PostgreSQL server roles or the shared document
folder. Back up those separately. Use the same major version of the PostgreSQL client tools
as the server.

The [optional Linux Restic job](./linux-server-install.md#optional-local-restic-backup)
pairs a fresh dump with the registered document folder under a short API pause. It verifies
a scratch restore before keeping 14 daily points. It does not replace PO or administrator
snapshots, a real database restore drill, or an independent off-server copy.

1. On the host running the API, create a private backup folder writable by the OS account
   running Open ERP. Set `OPEN_ERP_POSTGRES_BACKUP_DIR` to its absolute path and make `pg_dump`
   available on that account's `PATH`, or set `OPEN_ERP_PG_DUMP` to the executable's full path.
   The configured PostgreSQL role must be able to read all tables in the database.
2. Save the PostgreSQL connection in Open ERP under the OS account that will run the backup
   (section 3). Use the connection ID that `server_database save` printed (`show` lists it
   again). With a password login, the password stays in the account's credential vault and is
   not included in the command; with peer sign-in there is no password.
3. Run this manually first. Then schedule the same command under that account with the same
   environment variables. On the shop's Linux server, the install kit's
   `open-erp-backup.timer` does this nightly (see
   [step 14 of the Linux guide](./linux-server-install.md#14-check-the-backups)); on Windows,
   use Task Scheduler. Use an absolute path to the Python executable from the Open ERP
   environment in the scheduled task.

   ```powershell
   $env:OPEN_ERP_POSTGRES_BACKUP_DIR = 'D:\OpenERPBackups'
   $env:OPEN_ERP_PG_DUMP = 'C:\Program Files\PostgreSQL\17\bin\pg_dump.exe'
   python -m qms_common.postgresql_backup --connection 'postgresql:<saved-credential-id>'
   ```

   The command prints the completed archive path or exits nonzero with an error. Verify it
   runs unattended, monitor failures and available space, and configure retention and a
   protected off-server copy of the finished `*.dump` files. The app itself does not register
   a scheduled task, mirror archives, or prune PostgreSQL backups. The Linux kit's backup
   service deletes archives in the backup folder that are 14 or more days old, including PO
   deletion snapshots, but makes no off-server copy. Nightly is a starting point if losing up
   to a day of changes is acceptable.

Manual snapshots requested through the private API are staged on this host and published
with an audit entry for the requesting administrator. If the API reports an audit failure,
it will not keep the new archive. After an abrupt API-host shutdown during a manual backup,
check for leftover staging folders or archives without matching creation events before
relying on them. Scheduled backups run independently and should have their own job logs.

**Before deleting a PO:** Open ERP waits for a new archive before removing any records. In
API mode this runs on the API host (your PC in the loopback pilot). The required locks can
briefly delay writes to PO-related tables, but reads can continue. If the backup fails, times
out, or is not configured, nothing is deleted. This protection does not depend on the
scheduled task having run.

**Restore drill:** Create a new, empty scratch database first, then use an account with
permission to create its objects:

```powershell
pg_restore --exit-on-error --no-owner --no-acl --host localhost --username open_erp_app `
  --dbname open_erp_restore_test 'D:\OpenERPBackups\<archive>.dump'
```

Verify that expected records and relationships are present. For an accidental deletion,
restore to a separate database, not over live data: the archive is not a one-click undo, and
restoring over live data could erase later edits. If you need recovery to a specific minute
rather than to a saved archive, set up and test base backups with WAL archiving separately.

## 5. Connecting a client

1. On each workstation, open Open ERP's workspace chooser and choose the **Private Server**
   tab. A new PC first adds the server with **Connection Code...** and the code its
   administrator sends ([Linux guide step 9](./linux-server-install.md#9-make-the-https-certificate));
   a PC that trusts the API certificate's issuer by hand can skip it.
2. Enter the API's HTTPS URL (a connection code fills it in) and the Open ERP account username
   and password. The URL must match the certificate; do not enter PostgreSQL credentials.
3. Confirm the workspace identity. Use host-granted Shop Floor or Office roles to test the
   screens described in the
   [API guide](../packages/erp-api/README.md#what-the-server-workspace-opens).

### Disposable pilot rehearsal

- [ ] Use a disposable PostgreSQL workspace and test accounts; confirm the target before
  starting and leave live workspaces and credentials untouched.
- [ ] Connect two clients and verify Shop Floor cannot view prices or comments or perform
  Office-only actions, including through direct API requests.
- [ ] Exercise simultaneous edits and confirm stale updates are rejected. Disconnect and
  reconnect a client, revoke its session, and switch users on one workstation.
- [ ] Create a backup, restore it into a separate empty scratch database, and verify
  representative records, identities, audit history, and document recovery procedures.
- [ ] Record any failures before considering a production rollout; recheck local SQLite.

## 6. Migrating an existing SQLite database

Moving an existing single-user SQLite database onto the server is a deliberate, verified
step, not something the app does silently. The command below moves the **database** only;
copying the document folder and retiring the Google Drive copy are separate steps.

1. Back up the SQLite database and its documents first. Close Open ERP on every PC, let
   Google Drive (or other sync) finish, and copy the newest `.sqlite3` file to the server.
2. On the server, save the connection with `python -m erp_api.server_database save` (see the
   [API guide](../packages/erp-api/README.md#start-a-private-https-setup-pilot)) and keep the
   API stopped. Move **before** creating server accounts or entering records on the server:
   the move only goes into an empty database or a fresh Open ERP setup with no sign-ins and no
   records, so it never overwrites work.
3. Rehearse, then move, as the account that runs the API:

   ```bash
   python -m erp_api.server_migration check /srv/open-erp/Shop.sqlite3
   python -m erp_api.server_migration move /srv/open-erp/Shop.sqlite3
   ```

   `check` does the whole move, checks it, then undoes it, so nothing is kept. `move` repeats
   every check and keeps the result in one transaction. Both refuse a file that is not an
   Open ERP database, fails SQLite's integrity check, has broken record links, is older than
   work saved on another PC, or is marked open on another PC. The SQLite file is only read.
   The move keeps every record's ID and timestamps and the workspace ID (so the document
   folders still match), compares every copied value, sets number counters past the highest
   copied ID and re-runs setup. Leftovers from older versions (`historical_import_batches`,
   `material_plans.customer_id`) are kept.
4. Verify records, relationships and workflows on the server before switching production
   work over.
5. Keep the SQLite backup and the **Moved SQLite SHA-256** from the successful `move`.
   Check the copied documents, folder tags, file hashes and links, not only the database.
   Include the Sales check below before opening the new workspace for work.

### Copy legacy Sales files

The old desktop kept `Sales` beside SQLite. Qt uses `Sales` at the **top of the document
folder**. If there was a Sales folder, copy the entire tree, including hidden `.open-erp-id`
files, with the closed database. Keep the original untouched. With the API stopped, use the
**copied** SQLite file that still has `Sales` beside it and the matching destination root:

```bash
python -m erp_api.server_migration copy-sales "/srv/open-erp/documents/000 DATABASE/Shop.sqlite3" --document-folder /srv/open-erp/documents
```

The command runs offline, checks the database and `.open-erp-root`, and requires a distinct
`sales_customer` tag on each customer folder. It stages the copy, compares all relative
names, empty folders and SHA-256 hashes (including hidden tags) with the original, then
publishes `Sales` without removing the source. A matching folder already in place is verified
only. It refuses missing or duplicate tags, redirected paths, a changed source or a different
destination. Stop and reconcile any discrepancy; never merge over newer work. Neither `check`
nor `move` transfers documents.

Compare the result with the original PC's file inventory too: the command checks the copy
on this host, not the earlier transfer to it. Check dated files and saved Word notes in Qt.
After switching, use only the workspace Sales files, not the archived database-side copies.

### Retire the original desktop copy

**Production cutover only. Never do this during a trial.** First verify the live server's
records and documents, backups and recovery plan. Keep a separate backup of the old workspace.
Close Open ERP on every PC, let Drive finish syncing and keep everyone out until the switch
is complete. Update every PC. Only the operator can confirm that the server is ready; the
fingerprint checks the database bytes, not the documents or the server's current state.

Run this from a matching source installation on **one desktop**, not on the server. Use the
original SQLite file and the original document folder containing it, not the copy sent to
the server. Replace the sample paths and fingerprint:

```powershell
.\.venv\Scripts\python.exe -m erp_api.server_migration retire "G:\ERP\000 DATABASE\Shop.sqlite3" --document-folder "G:\ERP" --moved-sha256 "<64 hex digits from move>" --confirm RETIRE
```

This offline command refuses an open, stale, changed or mismatched workspace, SQLite journal
files and existing archives. If refused, investigate before retrying; do not delete journals
or force a newer database to match an earlier move. The command:

- Preserves the original database bytes as `Shop.sqlite3.open-erp-retired` and leaves
  `Shop.sqlite3.open-erp-retired.json` to block reopening or recreating the old path,
  even if sync brings the original filename back.
- Renames `.open-erp-root` to `.open-erp-root.retired`. Updated clients refuse to use
  or re-mark the retired folder. Documents and their hidden record tags stay in place.
- Attempts to undo a failed rename without overwriting anything. If interrupted, keep
  everyone out, preserve both copies and check the archive, database and markers before
  proceeding. Do not remove the stop marker to get past an error.

Wait for the renames and markers to sync to **every** PC. Make the old Drive tree read-only
using storage permissions; the command does not change sharing or file permissions. Remove
the old chooser entry and use **Private Server**. Older builds and offline PCs cannot be
relied on to respect the markers. For an isolated recovery drill, copy the archive to a
different, unsynced folder under a new `.sqlite3` name. It contains no work entered later
on the server.

### Owner export

Use this to take the **current** server workspace back to single-user SQLite or to leave
Open ERP with ordinary files. Once exported, you need neither Open ERP nor a running server
to find a drawing. This is an on-demand copy, **not a replacement for verified backups**.
If the server is lost and you have no export, first restore the paired PostgreSQL backup
and matching documents on an isolated host. Verify the restore and register that copy of
the document folder there before exporting.

**The output is unencrypted.** It includes Sales, employee and finance files as well as
readable business records. Get the owner's authorization and use private, protected storage
with enough room for the documents, database and JSON. Do not use a shared or synced folder.

1. On the trusted host, use the API's operating-system account and matching installation.
   Check its saved PostgreSQL connection with `python -m erp_api.server_database show`.
   The command uses only that account's registered document folder and checks its hidden
   marker. It is not a remote download.
2. Have everyone close Open ERP. Stop the API and other writers, including jobs that
   could restart it. Leave PostgreSQL running. `--confirm EXPORT` is your confirmation,
   **not** an automatic stop or restart.
3. Choose a **new absolute path** outside the documents, under an existing writable
   directory, without links or redirects. Keep the path short for Windows. For example,
   with the Linux installation kit and a private volume mounted at `/mnt/private`:

   ```bash
   sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_migration owner-export "/mnt/private/Owner Export" --confirm EXPORT
   ```

4. Check the result before relying on the copy:
   - **0:** Published with no detected gaps. The command compares file names, empty folders
     and SHA-256 hashes, rebuilds SQLite, checks relationships and compares exported values.
     It cannot detect a file that was never saved or referenced.
   - **3 (INCOMPLETE):** Available files are kept. Read `INCOMPLETE.txt` for missing or
     mismatched folders, external or unreadable links and changed files. Check the originals
     and repeat into a new directory after correcting the gaps.
   - **1:** Export failed. Check the reported problem, such as an existing destination,
     a nonportable name, changed source, unsupported table or failed verification. **2**
     means the command arguments or confirmation were invalid.
5. If the server remains the working copy, restart the API and resume paused jobs, even
   after a failed export. If switching to SQLite, verify the records and documents first
   and keep the server closed to edits. **Never enter work in both copies. They do not sync.**

**Find a document:** Open `START HERE.html` in a browser and press **Ctrl+F** for a part
number, or search `By part` in File Explorer. Check the customer and revision. The pages
link to the actual files, including recognized order attachments, quotes, invoices, packets
and material certificates whose names may not contain the part number. A *possible* match
is not proof a certificate applies. Browse `Documents` directly for anything not indexed.
The pages are a snapshot, not a live search. Move the entire export together, including
hidden tags, to keep the relative links working.

**Use the database:** In **Local Workspace > Open Existing...**, choose
`Documents/000 DATABASE/Open ERP.sqlite3`, then **Open Workspace**. The `JSON` folder
beside it has the readable module exports and recovery manifest. The business workspace
and record IDs stay the same. The copied `Documents` marker, SQLite and JSON use a **new
document folder ID** so even a PC that remembers the original finds the exported drawings.
Existing database files, the old `000 DATABASE` area, top-level database backup folders,
recycled files and server accounts, sessions and authentication history are not exported.
Keep the original verified backups for a full server restore.

**Go back to a server later:** Treat the export like any desktop workspace and follow
[section 6](#6-migrating-an-existing-sqlite-database) into a new, empty PostgreSQL database;
the move refuses a database that already has records. Create the server accounts again,
because they were not exported, then retire the SQLite copy. This return trip has not been
rehearsed yet.

## 7. Administration notes

- **Upgrades:** apply Open ERP and PostgreSQL upgrades in a compatible order; back up first.
- **Outages:** check the API and PostgreSQL services on the host, the API's private firewall
  rule, server certificate and hostname, and PostgreSQL's local authentication.
- **Backup/restore drills:** periodically restore a backup to a scratch database to confirm
  the backups are usable.

---

*This guide will be validated end-to-end on a reference setup - multiple clients connected
and an actual restore to another machine - before PostgreSQL support is released.*
