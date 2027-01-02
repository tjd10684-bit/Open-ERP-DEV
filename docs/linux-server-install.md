# Installing the Open ERP server on Linux

> **Status: training only.** On 2026-12-25 all 15 steps ran on
> the [reference server](./shop-server-hardware.md) (Ubuntu 24.04.5) with a training copy of the
> workspace and without copying the documents. On 2026-12-30 the training server switched
> to a [separate profile](#trying-it-out-first) with a fresh database and current documents;
> on 2027-01-01 that copy [became its standard setup](#making-a-staged-copy-the-standard-setup).
> The files in [`packaging/linux`](../packaging/linux) are also checked by automated tests
> on Windows and against a simulated Ubuntu 24.04 install. The shop hasn't switched over yet.
> Try it first with a **copy** of the shop's workspace while the shop keeps working as usual
> ([Trying it out first](#trying-it-out-first)), and read the [known limits](#known-limits)
> before switching the shop over.

This guide sets up the shop server: Ubuntu Server 24.04 LTS, PostgreSQL 17 and the Open ERP API
that the desktop app connects to. It assumes no Linux experience; every command is given in full.

**Server release: [v0.6.1](https://github.com/tjd10684-bit/Open-ERP-DEV/tree/v0.6.1)** for new
installs: it adds the [setup screens](#quick-way-the-setup-screens). Existing **0.5.3** servers
can keep running: [Open ERP 0.6.2](https://github.com/tjd10684-bit/Open-ERP-Downloads/releases/tag/v0.6.2)
and Windows 0.6.0 and 0.6.1 use the same API contract (2), and the server code is otherwise the same.
Use the server tag in step 4, not whichever tag is newest.

Background: the [PostgreSQL server setup](./postgresql-server.md) (network plans and how the
move works), [ADR 0023](./adr/0023-postgresql-multi-user-backend.md) (why PostgreSQL) and
[ADR 0028](./adr/0028-linux-server-peer-authentication.md) (why there is no database password).

## What gets installed

The server runs the same Open ERP code as the desktops, from the same GitHub repository. It is
not a separate program, and you don't use the Windows installer. You download the code with
`git` and install only the server parts: the API (the part the desktops talk to) and the
business logic behind it. They are listed in
[`packaging/linux/server-requirements.txt`](../packaging/linux/server-requirements.txt). No
windows, screens or desktop libraries are installed.

```text
Shop PCs: the Open ERP desktop app
    |   HTTPS on port 8443, checked against the shop's own certificate
    v
Linux server: the Open ERP API (the open-erp-api service, running as the "openerp" account)
    |   PostgreSQL's local connection; Linux vouches for the account, so there is no password
    v
PostgreSQL 17: the open_erp database
    nightly backup (open-erp-backup.timer) -> /srv/open-erp/backups, kept 14 days
```

| What | Where on the server |
| --- | --- |
| Open ERP code, downloaded with git | `/opt/open-erp/code` |
| The server's own Python | `/opt/open-erp/venv` |
| Server settings | `/etc/open-erp/api.env` |
| HTTPS certificate and key | `/etc/open-erp/tls` |
| The shop's certificate authority (keep private) | `/etc/open-erp/ca` |
| Home of the `openerp` account (its saved database connection) | `/var/lib/open-erp` |
| Document folder | `/srv/open-erp/documents` |
| Database backups | `/srv/open-erp/backups` |
| Optional local Restic repository (step 14) | `/srv/open-erp/restic` |
| Optional Prometheus settings and alert rules ([Server Health](#server-health-and-prometheus)) | `/etc/prometheus` |

## Before you start

- The server is assembled and passed the
  [first power-on checks](./shop-server-hardware.md#first-power-on-checks).
- A USB stick of 4 GB or more for the Ubuntu installer, and a Windows PC on the shop network.
- **A compatible desktop.** Windows 0.5.3 to 0.6.2 all work with Linux 0.5.3 and
  0.6.1. The phone's connection QR code needs Windows 0.6.1 or later. Versions
  from 0.4.9 check the API contract and explain which side to update at sign-in
  ([Updating Open ERP](#updating-open-erp)). Earlier versions don't check.
- About two hours.

**Reading the commands.** Type or paste each command on its own line. Replace:

- `192.168.1.50` with your server's address (step 1 shows how to find it). It is only an
  example; Deco networks use addresses such as `192.168.68.50`.
- `you` with the Linux login you create in step 1.

Commands that start with `sudo` run as the administrator. The first one asks for your
password; nothing shows while you type it. The "you should see" blocks are examples: dates,
IDs and numbers will differ.

## Quick way: the setup screens

> **New in server 0.6.1.** Server 0.5.3 doesn't include them. They have been tested against a
> practice server and the training server, but not yet on a blank machine: if a step stops or
> looks wrong, carry on with the numbered steps below and tell the developer.

The setup screens run this guide's steps in
the SSH window. Each step shows what is already done and the exact commands it would run, and
asks before changing anything. They cover steps 1 to 15. Step 13 shows the connection code
(`c` copies it) and shows ✓ while a PC is signed in; step 14 runs a backup when the newest one
is missing or older than a day; step 15 asks, restarts the server, and after you reconnect checks
that everything came back by itself. Restarts (steps 1 and 15) wait 10 seconds so the screens
close first and leave the SSH window tidy.
If `api.env` sends the API to another database (a staged profile's `APPDATA`, or a SQLite file in
`OPEN_ERP_DATABASE_PATH`), steps 5 to 8, 10 and 13 say which one and change nothing; see
[Making a staged copy the standard setup](#making-a-staged-copy-the-standard-setup).

After step 1's first six items (Ubuntu installed, fixed address, connected with `ssh`):

```bash
sudo apt install -y git python3-venv
sudo git clone --branch v0.6.1 https://github.com/tjd10684-bit/Open-ERP-DEV.git /opt/open-erp/code
sudo python3 /opt/open-erp/code/packaging/linux/open-erp-setup.py
```

Later, `sudo open-erp-setup` opens them again; `sudo open-erp-setup dashboard` goes straight to
the live meters. Everything they run is logged in `/var/log/open-erp-setup.log`. Use a window
of at least 80 × 24, such as Windows Terminal.

The screens run inside `tmux`, which comes with Ubuntu Server, so a dropped SSH connection
doesn't stop a running step: connect again and run `sudo open-erp-setup` to rejoin them where
they were. To leave them running on purpose, press Ctrl-b, then d. Without tmux (a minimized
install) they still work but say so; `sudo apt install -y tmux` adds it. A server already
installed from this guide moves to 0.6.1 with a [manual update](#manual-server-update),
because the updater doesn't apply changes to the Linux kit.

## 1. Install Ubuntu Server

1. On the PC, download **Ubuntu Server 24.04 LTS** from <https://ubuntu.com/download/server>
   and write it to the USB stick with [Rufus](https://rufus.ie). Use 24.04 even if a newer
   version is offered: Open ERP's server files are checked against the Python version that
   comes with it.
2. In the server's firmware (BIOS) settings, make it switch back on after a power cut. On ASUS
   boards: **Advanced > APM Configuration > Restore AC Power Loss > Power On**.
3. Plug in the USB stick, then start the server from it (on ASUS boards, press F8 while it starts
   for the boot menu). A stick plugged in while the firmware settings are open doesn't show in
   that menu until the next restart. Then:
   - In Ubuntu's first menu, choose **Ubuntu Server with the HWE kernel**. The reference
     board's network ports (Realtek RTL8126, 5 Gb) need a newer Linux than the standard one;
     without it, the installer finds no wired connection.
   - **Ubuntu Server**, not the minimized version.
   - **Network:** leave the wired connection on automatic (DHCP). You fix its address below.
   - **Storage:** use the entire 1 TB SSD. Untick **Set up this disk as an LVM group**: this
     server doesn't need LVM, and its guided layout leaves much of the disk unused (100 GB for
     the system on the first install).
   - **Profile:** your name, the server's name (for example `open-erp`), your login (`you` in
     this guide) and a strong password. This is your administrator login; Open ERP gets its own
     account in step 3.
   - **Ubuntu Pro:** skip.
   - **SSH:** tick **Install OpenSSH server**, so you can work on the server from a PC.
   - **Featured server snaps:** none.
4. When it finishes, choose **Reboot Now**, remove the USB stick and sign in on the server's
   screen. Check that the full server edition was installed:

   ```bash
   dpkg -l ubuntu-server 2>/dev/null | grep ^ii
   ```

   It should print a line starting `ii  ubuntu-server`. If it prints nothing, the installer set
   up the minimized version. Fix it with `sudo unminimize` (answer `y`), then
   `sudo apt install -y ubuntu-server`.
5. Give the server a fixed address. Run `hostname -I` to see its current address. In the Deco
   app, open **More > Advanced > Address Reservation**, add the server and reserve an address.
   Restart with `sudo reboot`, sign in again and check that `hostname -I` shows the reserved
   address.
6. From now on you can work from the PC. In PowerShell:

   ```powershell
   ssh you@192.168.1.50
   ```

   Type `yes` the first time, then your password. Right-click pastes into the window.
7. Set the time zone (the nightly backup runs at 02:30 server time) and install the updates:

   ```bash
   timedatectl list-timezones | grep America
   sudo timedatectl set-timezone America/Chicago
   sudo apt update
   sudo apt full-upgrade -y
   sudo reboot
   ```

   Use your own time zone from the list. The restart closes the connection; wait a minute and
   connect again with `ssh`.

## 2. Install PostgreSQL 17

Ubuntu 24.04 comes with PostgreSQL 16. The server uses 17, from the PostgreSQL project's own
package source, which also keeps it updated:

```bash
sudo apt install -y postgresql-common
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh
sudo apt install -y postgresql-17 python3-venv git
pg_lsclusters
```

The second command asks you to press Enter. `python3-venv` and `git` are for step 4. You should
see:

```text
Ver Cluster Port Status Owner    Data directory              Log file
17  main    5432 online postgres /var/lib/postgresql/17/main /var/log/postgresql/postgresql-17-main.log
```

PostgreSQL accepts connections only from the server itself. That is all Open ERP needs: the
desktops never talk to it directly. Leave its settings as they are.

## 3. Create Open ERP's account, database and folders

Open ERP runs as its own Linux account, `openerp`, which has no password and can't sign in.
PostgreSQL gets a login with the same name and lets that account in because Linux vouches for
it ("peer" sign-in), so no database password is stored anywhere.

```bash
cd /tmp
sudo adduser --system --group --home /var/lib/open-erp openerp
sudo chmod 750 /var/lib/open-erp
sudo -u postgres createuser openerp
sudo -u postgres createdb --owner openerp open_erp
sudo -u openerp psql -d open_erp -c 'SELECT current_user'
```

`cd /tmp` avoids a harmless "could not change directory" warning. The last command checks the
sign-in; you should see:

```text
 current_user
--------------
 openerp
(1 row)
```

Then create the folders, and let your own login read the backups and documents (this applies
the next time you sign in):

```bash
sudo mkdir -p /srv/open-erp/documents /srv/open-erp/backups /etc/open-erp
sudo chown openerp:openerp /srv/open-erp/documents /srv/open-erp/backups
sudo chmod 750 /srv/open-erp/documents /srv/open-erp/backups
sudo adduser "$USER" openerp
```

## 4. Download and install Open ERP

```bash
sudo git clone https://github.com/tjd10684-bit/Open-ERP-DEV.git /opt/open-erp/code
cd /opt/open-erp/code
sudo git tag --sort=-version:refname | head -5
```

The repository is public, so no GitHub login is needed. The last command lists tags for
both products. Switch to the published **server** version:

```bash
sudo git checkout v0.6.1
ls packaging/linux
```

Git says you are in a "detached HEAD" state. That is normal: it means "exactly this version".
`ls` must list the server files (`server-requirements.txt` and others); "No such file or
directory" means that version is too old for this guide. Use `sudo` for every `git` command
here: the code belongs to the administrator, and git refuses to work on it otherwise
("dubious ownership").

Even when a PC runs from source, keep the server on a published server tag. Use a
disposable server for development that needs unpublished API changes.

Now create the server's own Python and install the server parts, still in `/opt/open-erp/code`:

```bash
sudo python3 -m venv /opt/open-erp/venv
sudo /opt/open-erp/venv/bin/pip install -c packaging/linux/server-constraints.txt setuptools
sudo /opt/open-erp/venv/bin/pip install --no-build-isolation -r packaging/linux/server-requirements.txt
/opt/open-erp/venv/bin/pip check
```

The first `pip` command installs the exact version of the tool that packages Open ERP's own
folders. The second installs the server parts and the exact versions of everything they use
(locked in `server-constraints.txt`), all as ready-made packages, so nothing needs compiling.
`pip check` should say `No broken requirements found.`

Always install with these two commands. Installing a single folder (for example
`pip install -e packages/erp-api`) can download unrelated projects that happen to share names
with Open ERP's parts, such as `finance` and `invoicing`.

## 5. Connect Open ERP to its database

Every Open ERP command on the server runs as the `openerp` account (`sudo -u openerp -H`), from
the code folder. This one checks the sign-in and saves the database connection in that
account's settings:

```bash
cd /opt/open-erp/code
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_database save --peer --database open_erp --username openerp
```

You should see:

```text
The database is empty. Open ERP starts a new workspace in it when the server first runs.
Saved. Open ERP commands run by openerp now use open_erp on /var/run/postgresql:5432.
Connection ID for scheduled backups: postgresql:6f1c...
```

Copy the whole connection ID, starting with `postgresql:`; step 10 needs it. Despite the first
line, don't start the server yet: step 6 moves the shop's workspace in first. To list the
saved connection again:

```bash
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_database show
```

## 6. Move the shop's workspace onto the server

The move copies every record from the desktop workspace file (SQLite) into PostgreSQL and
compares every copied value. It keeps record numbers and the workspace's identity, so the
document folder still matches. It only reads the file, and it refuses a database that already
holds records, so it never overwrites work. Details are in
[PostgreSQL server setup, section 6](./postgresql-server.md#6-migrating-an-existing-sqlite-database).

Always start the server this way: a server started on an empty database doesn't create every
table yet. A new shop with no workspace can create one on a PC (**Open Existing... > Create
Local Workspace...** in the workspace chooser) and move that.

**On the PC:**

1. Close Open ERP on every PC, and wait until Google Drive shows that everything is up to date.
   Work saved after the copy stays in the desktop copy only.
2. Find the workspace file (the workspace chooser shows where it is), for example
   `Shop.sqlite3`. Next to it:
   - `Shop.open-erp-stamp.json` records the last save. Copy it too: the move uses it to refuse a
     copy that is older than the newest work. Older workspaces may not have one.
   - If `Shop.open-erp-in-use.json` is there, Open ERP is still open on a PC, or was not closed
     properly. Close it there first; the file disappears when Open ERP closes.
3. Open PowerShell in that folder (use `cd` and the folder's path) and copy both files to your
   home folder on the server. Put quotes around names with spaces:

   ```powershell
   scp Shop.sqlite3 Shop.open-erp-stamp.json you@192.168.1.50:
   ```

**On the server**, hand both files to the `openerp` account. Give them the same short name,
keeping their endings, so the move finds the stamp. Quote names with spaces here too, as in
`~/"My Shop.sqlite3"`, and skip the second line if there is no stamp file:

```bash
sudo install -o openerp -g openerp -m 600 ~/Shop.sqlite3 /var/lib/open-erp/shop.sqlite3
sudo install -o openerp -g openerp -m 600 ~/Shop.open-erp-stamp.json /var/lib/open-erp/shop.open-erp-stamp.json
```

Rehearse the move, then move:

```bash
cd /opt/open-erp/code
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_migration check /var/lib/open-erp/shop.sqlite3
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_migration move /var/lib/open-erp/shop.sqlite3
```

`check` does the whole move, checks it and undoes it; it ends with "Rehearsal passed. Nothing
was kept; the PostgreSQL database is as it was." `move` repeats every check and keeps the
result. It ends like this:

```text
Moved. The server now holds this workspace.
  From: /var/lib/open-erp/shop.sqlite3
  ...
  Moved SQLite SHA-256: <64 hex digits>
Next: keep the SQLite file as a backup, start the API, create the first server account,
then check the records and documents on the server. Do not retire a training copy.
```

Keep `/var/lib/open-erp/shop.sqlite3` until you are sure the server's copy is good. Save the
fingerprint for the [desktop retirement step](./postgresql-server.md#retire-the-original-desktop-copy)
after verifying the live server. **Never retire the desktop workspace during a trial.**

## 7. Create the first administrator

Server accounts are separate from the desktop sign-ins. Create the first one:

```bash
cd /opt/open-erp/code
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.auth_admin
```

It shows the database it works on, then asks for a username and a password of 12 or more
characters, twice:

```text
Workspace database: open_erp on /var/run/postgresql:5432
Administrator username: ...
Created the initial administrator account '...'.
```

This account is the server's **setup administrator**: it can make backups, change server
settings and manage accounts. To use the business screens too, give it the business **Admin**
role. The command asks for the username and a new password (you can type the same one again):

```bash
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.auth_admin --role admin
```

Being a setup administrator *and* having a role with Users & Permissions (Admin has it) is what lets this account add everyone
else from a PC in step 13.

The current Qt desktop puts account and role changes under **Administration > Users & Permissions**
and sessions, history and connection codes under **IT & Systems > Server Access**.
On the 0.5.3 desktop these tools are still together in **Database > Server Accounts...**.
The new layout does not require updating a 0.5.3 server.

**IT-only accounts (Qt 0.4.10 and newer):** in **Users & Permissions > Accounts > New Account...**,
enable **Setup administrator** and leave every role unticked. The technician
can sign in to **IT & Systems** without opening business modules. Conversely, the business
**Admin** role alone gives **Administration**, not server setup rights. The 0.4.9 desktop
still requires a business role.

Then link the account to your employee number. Without the link, records you enter show the
username instead of your name, and Time Tracker can't open your time. The command asks for the
username and the employee number:

```bash
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.auth_admin --employee
```

```text
Linked '...' to employee ....
The account was signed out everywhere; the change applies when it signs in again.
```

You can also link it later from a PC: **Users & Permissions > Accounts**, select the account,
**Link Employee...**, then sign out of Open ERP and back in. The `--role` option also changes an
existing account's roles: give a role id or name, and repeat it for several roles
(`--role shop_floor --role quality`); `--role none` removes them all. `--recover` resets a
forgotten administrator password.

## 8. Copy the document folder

The server keeps its own copy of the shop's document folder (drawings, certificates, PDFs) and
hands its files to the PCs through the API ([ADR 0029](./adr/0029-api-serves-document-files.md)).
Open ERP recognizes the folder by a hidden `.open-erp-root` file inside it, so copy the whole
folder, hidden file included.

On the PC, **Database > Document Folder...** in Open ERP shows where the folder is. If Google
Drive streams it, mark the folder **Available offline** first, so the copy doesn't wait for
downloads. In PowerShell, go to the folder that contains it and copy it (this can take a
while):

```powershell
scp -r "Shop documents" you@192.168.1.50:documents-copy
```

On the server, check that the hidden file arrived, put everything in place and register the
folder:

```bash
ls -a ~/documents-copy
sudo cp -a ~/documents-copy/. /srv/open-erp/documents/
sudo chown -R openerp:openerp /srv/open-erp/documents
cd /opt/open-erp/code
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_pilot --document-folder /srv/open-erp/documents
```

`ls -a` must list `.open-erp-root`, and the last command should print
`Server document folder: /srv/open-erp/documents`. If the workspace file sits inside the
document folder, the copy brings it along.

**If there was a Sales folder beside SQLite**, keep the API stopped. Use the copied
database **beside those Sales files**, not the separate database used for `move` in step 6.
For example, if the database was under `000 DATABASE`:

```bash
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_migration copy-sales "/srv/open-erp/documents/000 DATABASE/Shop.sqlite3" --document-folder /srv/open-erp/documents
```

This verifies and copies the tagged folders into `/srv/open-erp/documents/Sales`. If SQLite
was outside the document folder, bring its adjacent `Sales` directory with it and use that
database's path instead. Follow the [Sales verification steps](./postgresql-server.md#copy-legacy-sales-files).
Keep the original and the staging copy until all document checks pass.

If the shop never set up a document folder, skip the copy and run only the last two commands: the
last one sets up the empty folder instead. A workspace that has a document folder always needs the
hidden file in the server's folder; without it the last command says
`/srv/open-erp/documents is not marked as an Open ERP document folder`. To try the server
without copying the documents, copy just that file. On the PC, from the folder that contains
the document folder:

```powershell
scp "Shop documents\.open-erp-root" you@192.168.1.50:
```

Then on the server:

```bash
sudo install -o openerp -g openerp -m 644 ~/.open-erp-root /srv/open-erp/documents/.open-erp-root
rm ~/.open-erp-root
cd /opt/open-erp/code
sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_pilot --document-folder /srv/open-erp/documents
```

The server then has no documents of its own, so its file lists start empty. That is fine for a
trial (see below).

> **How the PCs reach this folder.** The API checks the person's role and records changes.
> In the record file lists (Part Builder drawings, PO customer documents, Job Documents,
> Employee Files and Sales Files), **Open** downloads a private copy and **Send Back Changes** returns
> edits. Removed files stay in the hidden `.open-erp-recycle` area for 90 days.
>
> **Check both versions before a trial.** The [file rollout](./adr/0029-api-serves-document-files.md#rollout)
> describes the source, not necessarily the installed release. With matching builds from
> current source, Qt also uses the server for generated documents, material certificates,
> Quality Builder, Shop Board PDFs, PO supporting files, Finance attachments, Document
> Inbox, Part Builder's Save As drawing copy, Folder Cleanup, Crystal Ball reports, calibration
> PDF viewing, confirmed record-folder moves and Sales documents (`sales-documents` in `/health`). The
> 0.4.9 installer includes those changes; 0.4.8 and older don't. With an older installer, skip
> actions not yet moved in your versions, including Folder Cleanup on 0.4.8:
> the PC can still find and change the shop's **real** folder even during a trial.

## 9. Make the HTTPS certificate

The desktops talk to the server over HTTPS, so nobody on the network can read or change what
is sent. This script creates the shop's own certificate authority (the first time only) and the
server's certificate for its address:

```bash
cd /opt/open-erp/code
sudo bash packaging/linux/make-certificates.sh 192.168.1.50
```

You should see:

```text
Created the shop certificate authority in /etc/open-erp/ca (valid for 10 years).
Server certificate for 192.168.1.50, valid until Mar 31 14:02:11 2029 GMT:
    /etc/open-erp/tls/server.pem and /etc/open-erp/tls/server-key.pem
Restart the API to use it: sudo systemctl restart open-erp-api

Connection code for new PCs. It is not secret: send it to whoever sets up a PC, who pastes it
into Open ERP (Private Server, Connection Code...):
    open-erp://192.168.1.50:8443?ca-sha256=3c5e...
PCs that already trust the shop certificate need nothing new. To trust it by hand instead,
install /etc/open-erp/tls/shop-ca.crt on the PC; "certutil -dump shop-ca.crt" must show this fingerprint:
    Cert Hash(sha256): 3c5e...
```

Ignore the restart line for now; the API starts in step 12. Keep the **connection code**, for
example in a text file on your own PC: each PC pastes it in step 13. It holds the server's
address and the fingerprint of the shop's certificate authority, so Open ERP can check that it
reached this server and no other. It isn't a password, but it must come from you: a code from
anyone else could send a PC to the wrong server. Open ERP keeps the authority for that one
server in its own settings, so the PCs need no administrator window and Windows' trusted list
stays as it is. Once the server runs, **IT & Systems > Server Access > Connection Code**
lets you check and copy the same code again.

The server certificate lasts 825 days. Before it runs out, run the script again and restart the
API; the PCs need nothing new, because the shop's certificate authority, and with it the code,
stays the same. If the server's address changes, the code changes with it: give every PC the
new one.

### Trusting the certificate by hand

The older way, used by PCs set up before connection codes and by an Open ERP without
**Connection Code...**. Windows then trusts the shop's certificate authority for every program.
On the PC, in PowerShell:

```powershell
scp you@192.168.1.50:/etc/open-erp/tls/shop-ca.crt .
certutil -dump shop-ca.crt
```

The first time a PC connects, `scp` asks `Are you sure you want to continue connecting
(yes/no/[fingerprint])?`. Type the whole word `yes`; anything else, such as `y`, only asks
again. Then it asks for your Linux password. Use a PowerShell window opened from the Start
menu: one started by another program, such as VS Code, can stop at this question.

Check that its `Cert Hash(sha256)` line, near the end of the long output, matches the one the
script printed; that proves the file wasn't swapped on the way. Then trust it, from a PowerShell
window opened with **Run as administrator**, in the same folder. Its title bar starts with
**Administrator:**; the `C:\WINDOWS\system32>` prompt alone doesn't mean it is one.

```powershell
certutil -addstore -f Root shop-ca.crt
```

Or double-click the file and choose **Install Certificate > Local Machine > Place all
certificates in the following store > Trusted Root Certification Authorities**.

A PC that trusts the authority this way also needs nothing new when the server's address
changes, only the new address. The shop's certificate authority can vouch only for private
network addresses, never for websites, so trusting it doesn't put the PCs' web browsing at risk.

## 10. Fill in the server settings

```bash
cd /opt/open-erp/code
sudo install -m 640 -g openerp packaging/linux/api.env.example /etc/open-erp/api.env
sudo nano /etc/open-erp/api.env
```

Change the three values marked `CHANGE`:

- `OPEN_ERP_BIND_ADDRESS` and `OPEN_ERP_PILOT_HOST`: the server's address.
- `OPEN_ERP_BACKUP_CONNECTION`: the connection ID from step 5.

Keep each line as `NAME=value`, with no spaces or quotes. Save with **Ctrl+O** and **Enter**,
then leave with **Ctrl+X**.

## 11. Turn on the firewall

Find the shop network's address range:

```bash
ip -4 route | grep 'proto kernel'
```

The range is the first thing on the line, for example `192.168.1.0/24` in
`192.168.1.0/24 dev enp5s0 proto kernel scope link src 192.168.1.50`. Deco networks often use
`192.168.68.0/22`. Allow SSH, and the API only from that range:

```bash
sudo ufw allow OpenSSH
sudo ufw allow from 192.168.1.0/24 to any port 8443 proto tcp
sudo ufw enable
sudo ufw status
```

Answer `y` when `ufw enable` warns about SSH connections: the first rule keeps yours open.
PostgreSQL stays closed to the network. These rules don't cover Tailscale, if you add it; its
own [access rules](#access-rules) do.

## 12. Start the server

```bash
cd /opt/open-erp/code
sudo cp packaging/linux/open-erp-api.service packaging/linux/open-erp-backup.service packaging/linux/open-erp-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now open-erp-api open-erp-backup.timer
systemctl status open-erp-api --no-pager
```

These are system services: they start whenever the server starts, and the API restarts by
itself if it stops unexpectedly. The status should say `active (running)`. The API's log has
the details:

```bash
journalctl -u open-erp-api -n 50 --no-pager
```

It should include `Uvicorn running on https://192.168.1.50:8443 (Press CTRL+C to quit)`. Then
check the whole chain (certificate, address and API) from the server:

```bash
curl --cacert /etc/open-erp/tls/shop-ca.crt https://192.168.1.50:8443/v1/compatibility
```

An answer like `{"api_version":"1","contract":2,"oldest_client_contract":2}` means it works:
the API answered over checked HTTPS. This is the one address that answers without signing in.

Don't repeat this check from a PC with `curl.exe` or PowerShell's `Invoke-WebRequest`: Windows'
own HTTPS check refuses the server's certificate even on a PC that trusts the shop's
certificate authority ([known limits](#known-limits)). Open ERP accepts it; step 13 checks the
connection from a PC.

## 13. Connect the PCs

Start Open ERP on your own PC. In the workspace chooser, open the **Private Server** tab and
choose **Connection Code...**. Paste the code from step 9 and choose **Check Code**. Open ERP
ticks off four steps: it reads the code, reaches the server, checks the server's certificate
against the code and saves it on this PC. If a step fails, the window says why
([troubleshooting](#troubleshooting)). Choose **Continue to Sign In**: the server's address is
now filled in. Enter the **Username** and **Password** of the account from step 7 and choose
**Open Workspace**. Check that customers, jobs, the schedule and invoices look right before
anyone relies on the server.

A PC that trusts the certificate by hand ([step 9](#trusting-the-certificate-by-hand)) doesn't
need the code: type `https://192.168.1.50:8443` as the **Server URL (HTTPS)** instead.

Then add everyone else from this PC: **Administration > Users & Permissions > Accounts > New Account...**. Give
each person a username, a password of 12 or more characters (tell them yourself), one or more
roles and, for Time Tracker, their employee. Confirm with your own password when giving roles.
For an existing account, select it and choose **Give Roles...**. The **Roles** tab changes what
each role includes or adds the shop's own roles; a person with several roles gets everything
any of them allows. **IT & Systems > Server Access** shows who is signed in and the history of changes.
Setup administrators without owner access have limited sign-in controls on this page instead.

Each person then connects their PC the same way, with the code and their own username and
password. In **Server Access > Connection Code**, choose **Check Connection Code**, then **Copy**.
This checks the code the way their PC will. Send it yourself, by email or message, so they know it
comes from you.

## 14. Check the backups

The database is backed up every night at 02:30, or as soon as the server is switched on if it
was off then. Run one now and check it:

```bash
sudo systemctl start open-erp-backup
sudo ls -lh /srv/open-erp/backups
systemctl list-timers open-erp-backup.timer --no-pager
```

`ls` should list a file such as `open-erp-20270104-083012-<letters>.dump` (the time in the
name is UTC), and `list-timers` shows the next run. If it failed,
`journalctl -u open-erp-backup -n 50 --no-pager` says why.

- **Backups older than 14 days are deleted**, including the ones the server makes before
  deleting a purchase order and test backups made from the desktop. Copy any you want to keep
  longer somewhere else.
- **By default, documents aren't in the nightly backup.** Use the paired option below or
  arrange a coordinated backup of `/srv/open-erp/documents` with the shop's own provider.
- **Copy backups off the server regularly**: a backup on the same machine is lost with it. For
  example, from a PC:

  ```powershell
  scp "you@192.168.1.50:/srv/open-erp/backups/open-erp-*.dump" .
  ```

**Restore drill.** A backup only counts once it has been restored. Every few months, restore
the newest one into a scratch database and look at it. `sudo ls -t /srv/open-erp/backups | head -1`
shows the newest file's name:

```bash
cd /tmp
sudo -u postgres createdb --owner openerp open_erp_restore_test
sudo -u openerp pg_restore --exit-on-error --no-owner --no-acl --dbname open_erp_restore_test /srv/open-erp/backups/<newest file>
sudo -u openerp psql -d open_erp_restore_test -c '\dt'
sudo -u postgres dropdb open_erp_restore_test
```

`\dt` lists the restored tables; the last command deletes the scratch database. Never restore
over `open_erp` itself
([why](./postgresql-server.md#4-set-up-server-side-backups)).

### Optional local Restic backup

**Rehearse on a disposable server first.** This changes the existing 02:30 job, not the
desktop or API. A catch-up run after a missed night can interrupt work. Arrange an idle
window; don't run a migration, start the API by hand or edit the files or database during
capture. Only the API service is paused, not PostgreSQL. A site with other writers must
stop those too.

```text
Check connection, folder marker, repository and password
    -> pause a running API -> dump PostgreSQL + snapshot documents -> resume API
    -> restore that snapshot privately -> compare files and read dump -> keep 14 daily points
```

The snapshot contains **one** complete database dump and the whole registered tree,
including hidden tags, the recycle area, Sales and anything left under `000 DATABASE`.
It does not grant desktops access to that sealed area. Keep old desktop archives separately
after migration checks, not as a growing backup collection inside the document tree.
Links and special files are refused. Restic reuses unchanged data, but each verification
needs temporary free space in `backups` for a full workspace. Protect that volume: the
standalone dumps and scratch restore are not encrypted by Restic there. Protect server
roles, certificates, settings and recovery keys separately.

**One-time setup** (administrator, after the default backup works):

1. Install an official Linux Restic executable as root-owned `/usr/local/bin/restic`
   following the [signed download instructions](https://restic.readthedocs.io/en/stable/020_installation.html).
   The provider was tested with Restic 0.20.0. Check `/usr/local/bin/restic version` and
   that the matching `pg_restore` is beside `pg_dump`. No new Python or desktop dependency.
2. Choose dedicated local storage, preferably a separate disk. If using a mount, verify
   it is mounted at the intended path **before** creating the repository. Use the paths
   below or adjust `RESTIC_REPOSITORY` in the drop-in. Never put it inside `documents`
   or `backups`. No scheduled run initializes a missing repository.
3. Generate a strong password in the shop's password manager. Keep a tested independent
   copy away from this server: **losing every key means losing the backup**. For a *new*
   repository only, enter that same password at the Restic and systemd prompts. The last
   command writes a root-only file and refuses to replace an existing one. Do not put the
   password in `api.env`, a script, a command argument or a ticket.

   ```bash
   sudo install -d -m 700 -o openerp -g openerp /srv/open-erp/restic
   sudo -u openerp -H /usr/local/bin/restic -r /srv/open-erp/restic init
   sudo bash -c 'set -C; umask 077; systemd-ask-password "Restic password:" > /etc/open-erp/restic-password'
   ```

4. Enable the [drop-in](../packaging/linux/workspace-backup.conf) only after checking
   that the connection ID in step 10 matches the selected server and step 8 registered the
   complete document tree. Keep the [service helper](../packaging/linux/backup-api.sh)
   and checkout root-owned. Only that helper controls the API; the dump, file reads,
   Restic and restore checks run as `openerp`. Systemd supplies the password file to the job.

   ```bash
   cd /opt/open-erp/code
   sudo install -D -m 644 packaging/linux/workspace-backup.conf /etc/systemd/system/open-erp-backup.service.d/workspace-backup.conf
   sudo systemctl daemon-reload
   sudo systemctl start open-erp-backup
   sudo journalctl -u open-erp-backup -n 50 --no-pager
   systemctl is-active open-erp-api
   ```

Look for **Verified local snapshot** with the final full ID, **Applied local retention**
and a successful service exit. Reconnect from a PC. Capture has a 15-minute timeout;
measure the actual pause. On failure systemd also runs the resume step, but an intentionally
stopped API stays stopped. Check the API and the journal immediately after any failure.
If preflight fails, the job fails before the pause or dump; it does **not** fall back silently.
To revert to the database-only timer, first turn off [monitoring and Retry](#optional-backup-status-and-retry)
if installed. Then move `workspace-backup.conf` out of the service's `.d` folder, run
`sudo systemctl daemon-reload` and repeat the default check above.

The service restores the exact new snapshot, runs `restic check`, compares every relative
name, empty folder and file SHA-256, and reads the custom archive through `pg_restore` without
executing its SQL. Only then does it change the pending tag to `open-erp-<workspace UUID>`
(which changes the snapshot ID) and retain the last **14 days with successful backups**,
one per day for that workspace. An incomplete run can leave `-pending` snapshots; inspect
them separately, never use them as verified points. Check for leftover `.open-erp-verify-*`
folders after a hard interruption. The existing 14-day standalone dump cleanup runs only
after success. PO deletion and manual snapshots remain database-only and never pause the API.

**Check the recovery password.** In a private terminal, use the independent copy at
Restic's `enter password for repository:` prompt, not at the Linux or sudo prompt.
The empty environment prevents use of a saved password setting. This read-only check
opens the repository without displaying its configuration. It does not test a restore.

```bash
cd / && sudo -H -u openerp /usr/bin/env -i HOME=/var/lib/open-erp PATH=/usr/local/bin:/usr/bin:/bin \
  /usr/local/bin/restic --no-cache --no-lock -r /srv/open-erp/restic cat config >/dev/null && echo PASS-LOCAL
```

**Paired restore drill.** Use the independently stored password, not the service credential.
On an isolated host with the repository available, list full IDs and choose the verified
one from the journal, not `latest`. Use a new private folder and a new scratch database;
stop on any error, especially if `createdb` reports the name already exists.

```bash
cd /tmp
sudo -u openerp -H /usr/local/bin/restic -r /srv/open-erp/restic snapshots --json
read -r -p 'Verified full snapshot ID: ' snapshot
drill=$(sudo -u openerp mktemp -d /srv/open-erp/backups/drill.XXXXXXXX)
sudo -u openerp -H /usr/local/bin/restic -r /srv/open-erp/restic restore "$snapshot" --verify --target "$drill/recovered"
sudo -u openerp ls -la "$drill/recovered/documents"
sudo -u openerp cat "$drill/recovered/documents/.open-erp-root"
sudo -u openerp ls "$drill/recovered/backups"
read -r -p 'Recovered dump filename: ' dump
sudo -u postgres createdb --owner openerp open_erp_restore_test &&
  sudo -u openerp pg_restore --exit-on-error --no-owner --no-acl --dbname open_erp_restore_test "$drill/recovered/backups/$dump"
sudo -u openerp psql -d open_erp_restore_test -c "SELECT key,value FROM suite_metadata WHERE key IN ('workspace_id','document_root_id')"
```

These paths assume the standard sibling directories; other layouts restore relative to
their common parent. Compare `workspace_id` to the tag and `document_root_id` to the marker's
`root_id`. Check record links, drawings, Sales notes, certificate hashes, financial totals
and board positions. Record the ID, results and elapsed time, then remove only the scratch
database and private drill folder. Never register the restored folder against the live API.

**Local only:** this job does not upload anything or create an immutable copy.
Complete the [recovery roadmap](./workspace-and-access-roadmap.md#7-backup-and-recovery-decision-2026-12-29)
before relying on this for disaster recovery. Do not assume Restic encryption alone meets
controlled-data requirements.

**Training result (2026-12-29).** A temporary service using the paired job on PostgreSQL
17.12 and Restic 0.20.0 recovered automatically after a forced timeout in place of the
capture step. A real run then paused the API for 1.75 s including the comparison baseline.
Restoring to a new database and folder on the same host and comparing took 2.13 s.
All 105 public tables (22,849 rows), 18 files, empty folders and workspace identities
matched the source. Only 4 of 236 record folders and 1 of 10 certificate hashes could be
verified on **either** side. Repeat with a complete tree and separately stored keys before
cutover; these timings do not measure a full server rebuild. The test did not install the
drop-in or change the nightly timer.

After the rehearsal, the training server enabled the paired job on the existing timer.
The first manual service run verified a snapshot and the API returned over HTTPS.
Check `sudo journalctl -u open-erp-backup -n 50 --no-pager` after the next scheduled
run as well. `list-timers` shows that the timer fired, not that recovery checks passed.

### Optional off-site copy with rclone

**Synthetic data only.** On 2026-12-29 a temporary Linux service copied two verified **synthetic**
revisions to a new encrypted Google Drive repository. The pending third revision stayed
local. A repeat left the same two remote IDs. With the local test repository unavailable,
`restic check --read-data` passed and both restored files matched byte for byte. HTTPS
and the local timer were active before and after. The temporary service and test keys
were removed. The connection was subsequently replaced as described below. **No scheduled
upload or transfer of ERP records was authorized or enabled.** This is not a server
rebuild or a protected archive.

**Connection and rehearsal:**

1. Verify the [signed rclone download](https://rclone.org/release_signing/) for the
   server architecture before installing the root-owned executable at `/usr/local/bin/rclone`
   (tested with v1.76.1). For [Google Drive](https://rclone.org/drive/), use a dedicated
   Desktop OAuth client with the Drive API enabled. Configure only `drive.file` for the
   `erpdrive` remote, not full Drive access. Use a new folder created by this app, not
   the shop's synced document tree. Do not assume this destination is approved for CUI.
2. For a connection used only by the Google account creating it, choose a new
   [Personal mode project](https://support.google.com/cloud/answer/15544987?hl=en#personal-mode-onboarding).
   It is permanently limited to that account. An existing External app cannot be
   converted. [External/Testing authorization](https://support.google.com/cloud/answer/15549945?hl=en)
   for Drive expires **seven days after consent**, including the refresh token.
   Personal mode removes that limit, not the possibility of revocation or expiry
   through inactivity. Protect recovery access to the account and original client.
3. Run rclone configuration as `openerp` with the option
   `--config /var/lib/open-erp/.config/open-erp-drive/rclone.conf`. Keep that directory private
   (0700) and the file 0600, both writable by `openerp` for token refresh. Use a private
   [SSH loopback tunnel](https://rclone.org/remote_setup/#configuring-using-ssh-tunnel)
   for port 53682 and open the sign-in link locally. No public port is needed. Keep the
   client JSON, login link, token and configuration out of logs, chat and the workspace.
   When changing clients, authorize a private candidate configuration and verify renewal
   before replacing the current one. [Per-file access follows the client ID](https://rclone.org/drive/#drive-file):
   a replacement client does not automatically see the old client's backup folders.
   Never retire a client protecting real backups without a separate tested recovery path.
4. Rehearse with **two disposable repositories** and distinct passwords. Initialize the
   empty destination explicitly with [Restic's copy setup](https://restic.readthedocs.io/en/stable/045_working_with_repos.html)
   (`init --from-repo ... --copy-chunker-params`). Use generated files and a fresh workspace
   UUID. Point the trial service only at those test paths and credentials. Repeat the copy,
   take the test source offline and verify both versions from the destination alone.

**Training connection (2026-12-29).** After the dummy trial, the operator switched to
Personal mode. With the new client, rclone reached Drive, renewed access after the
temporary cache was marked expired, and saved the renewal for a second process. A new
synthetic trial then copied only the two verified versions and kept both IDs on retry.
With the local test repository offline and its password file removed, the full Drive
check and both restores passed using the separate temporary off-site password. The API
and timer remained active. This trial used disposable credentials.

Repeat the read-only access check after the original seven-day window (2027-01-06 or
later); success requires a zero exit without a Google sign-in:

```bash
sudo -H -u openerp /usr/local/bin/rclone about erpdrive: \
  --config /var/lib/open-erp/.config/open-erp-drive/rclone.conf >/dev/null && echo 'Drive check passed'
```

**Recovery kit.** Use distinct local and off-site Restic passwords. Verify that the
shop can open its password manager from another device. Check the emergency copies
against the saved entries and secure them off site. Separately protect an encrypted
copy of the original Desktop client JSON and a backup way to sign into Google. Drive
access retrieves encrypted files; it does not replace the Restic password. Do not
keep the only recovery materials in the account or backup they unlock.

**Permanent destination (2026-12-29).** The operator initialized
`rclone:erpdrive:Open-ERP-Backups` once, matching the read-only local repository's
chunking settings for future deduplication, **not** copying its snapshots. Keep this
folder and its single synthetic recovery point. **Do not delete or reinitialize it.**
The new off-site password was entered interactively, not installed on the server.

**Independent recovery passed.** On a separate Windows PC the operator downloaded the
whole test repository as a ZIP from the Drive website. The first 12 characters of the
snapshot ID matched the server's reference. Using the independently held password and
only the downloaded copy, Restic `check --read-data` and `restore <full ID> --verify`
passed. The only file, `open-erp-recovery-check.txt` (80 bytes), matched SHA-256
`2e2c93bacbb010ac04ed405dff5d213365e303d47d9ea98dce64b2bfcc2eeaae`.
This small ZIP drill needed neither SSH nor the server's Drive configuration. It
does not establish recovery of the ERP database and documents.

**Before any real transfer**, approve the data and destination. Before unattended
operation, also confirm continued authorization and test scheduled retries and alerts
for both failed and missing runs. The training server has no automatic upload configured.
The [optional service](../packaging/linux/open-erp-offsite.service)
expects root-only `/etc/open-erp/offsite.env` with `OPEN_ERP_BACKUP_WORKSPACE` (the workspace
UUID, **not** the connection ID) and `OPEN_ERP_OFFSITE_REPOSITORY=rclone:erpdrive:dedicated-folder`.
Systemd supplies the existing local password and a separate `/etc/open-erp/restic-offsite-password`
via `LoadCredential`. Keep both source files root-only; do not loosen permissions for the job.

The [copy worker](../packaging/linux/copy-verified.py) selects only the exact verified
workspace host and tag. It copies missing full IDs, matches original ID, tree and time
across repositories, and runs `restic check`. It never initializes a repository, prunes
history or changes local retention. For recovery, use `restic snapshots --json` against
the **remote** repository with its own password; the current IDs differ from local IDs.
Run `check --read-data` and `restore <full remote ID> --verify --target <new private folder>`,
then follow the paired restore checks above. Keep a separate offline or immutable copy.

The kit installs **no trigger**. Only after approval and a successful drill should the
paired job request the separate service via `OnSuccess=open-erp-offsite.service`. Never
make local success depend on the network. The optional unit retries failures after 15
minutes, limited to three starts in six hours. Check its journal separately; alert on
missing or failed copies. Only points still retained locally can be caught up later.

**Local outage drill (2026-12-29).** With a disposable rclone destination disconnected,
two simulated daily backups of synthetic documents and mock dumps verified locally.
Both copy attempts exited 1 without changing local history. After reconnection a manual
run copied both verified points; a repeat copied none. The pending point stayed local
and the existing destination marker survived. A full data check and both exact restores
passed without the original files, local repository or local key. This tested the worker,
not a Google outage, the systemd retry schedule or notification delivery.

### Optional Backup Status and Retry

**Available in 0.4.9.** Rehearse on a disposable workspace before using it in the shop.
This requires an updated server and Qt client,
the working [paired job](#optional-local-restic-backup) and its 02:30 server-time schedule.
It sends no monitoring data outside the shop. It cannot warn you if the server is down
and nobody can sign in.

1. Start with **local monitoring only**. Outside working hours, with users signed out
   and both jobs idle, check the selected database (substitute its name for `open_erp`):

   ```bash
   sudo -u openerp psql -d open_erp -Atc "SELECT value FROM suite_metadata WHERE key='workspace_id'"
   ```

   Compare the result with the workspace UUID in the verified local snapshot tag. It is
   **not** `OPEN_ERP_BACKUP_CONNECTION` from step 10. Create a root-owned, mode 600
   `/etc/open-erp/backup-status.env` with just these lines, replacing the placeholder:

   ```text
   OPEN_ERP_MONITOR_WORKSPACE=<workspace UUID>
   OPEN_ERP_MONITOR_OFFSITE=0
   ```

2. Keep `workspace-backup.conf` installed. Use the updated API unit (preserve any site
   customizations) and add the [status hooks](../packaging/linux/backup-status.conf):

   ```bash
   cd /opt/open-erp/code
   sudo install -m 644 packaging/linux/open-erp-api.service /etc/systemd/system/open-erp-api.service
   sudo install -D -m 644 packaging/linux/backup-status.conf /etc/systemd/system/open-erp-backup.service.d/backup-status.conf
   sudo systemctl daemon-reload
   sudo systemctl restart open-erp-api
   ```

   Systemd maintains private directories for the `openerp` account. The job records
   attempts and successful finishes in `/var/lib/open-erp-backup-status` per workspace
   and destination. An interrupted attempt does not replace the last verified time.
   Old runs are not imported: expect a warning until a monitored run succeeds. Click
   **Backup needs attention - Review** in the Qt status bar or open **IT & Systems >
   Database & Backups > Backup Status**. Compare the results with the journal, retention
   result and API health.
   A new database dump alone is not a verified paired backup.

3. **Optional local Retry.** First check that `/run/open-erp-retry` contains no pending
   request. Install the [watcher](../packaging/linux/open-erp-retry@.path) only if setup
   administrators may interrupt the API for a full backup:

   ```bash
   sudo install -m 644 packaging/linux/open-erp-retry@.path /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now open-erp-retry@backup.path
   ```

   The API creates only an empty request file in that private runtime directory. No sudo
   rights are needed for the API. Systemd starts `open-erp-backup.service` and the job
   clears the request on exit. **Queued is not verified.** In a training drill, check a
   failed start, interruption, API return and a successful Retry. Verify the request
   disappears, the job runs only once and the screen agrees with the journal. A signal
   left without a systemd job for over two minutes, or without its watcher, means status
   is unavailable. Inspect the service and watcher before re-enabling or retrying.

4. **Off-site is a separate decision.** Only with approval to transfer the data and
   a tested, independently configured [off-site job](#optional-off-site-copy-with-rclone),
   match `OPEN_ERP_BACKUP_WORKSPACE` to the monitored UUID. Install `backup-status.conf`
   also in `/etc/systemd/system/open-erp-offsite.service.d/`, set `OPEN_ERP_MONITOR_OFFSITE=1`,
   reload systemd and restart the API. If separately authorized, enable
   `open-erp-retry@offsite.path` using the template in step 3. That Retry only runs
   `open-erp-offsite.service`, without stopping the API. Monitoring does not schedule
   transfers, add credentials or install an `OnSuccess` trigger.

**Reading the screen.** PostgreSQL setup administrators see problems at sign-in and can
refresh the window manually or leave it open for 30-second updates. After two hours'
grace (04:30 server time), look for a verified run started since 02:30 that day. Before
then, yesterday's run is due. A copy started before the due local point was verified
does not count as covering it. A job waiting for automatic retry is shown separately;
manual Retry is blocked while a job is queued, running, retrying or cannot be checked.

**Training result (2026-12-30, local only).** The first sign-in warned because there
was no monitored history, not because the earlier backups failed. One desktop Retry
started exactly one paired backup. The journal and desktop agreed on verification at
12:34 EST, and Retry became unavailable as expected. Retention completed, the request
cleared, the watcher returned to waiting and checked HTTPS passed. Check the next
unattended 02:30 run separately. This did not simulate a failed or interrupted job.

**To turn it off**, first disable and stop the installed `open-erp-retry@...path`
watchers, resolve pending requests and wait for jobs to finish. Move the monitoring
drop-ins out of the service directories **before** removing `backup-status.env` (the
hooks require that file). Reload systemd, restart the API and recheck the nightly job.
Removing monitoring does not stop an independently scheduled off-site job.

## Server Health and Prometheus

**Needs Open ERP 0.5.0 or newer on the server and the desktop.** Setup administrators open
**IT & Systems > Server Health** to see nine checks: the Open ERP service, database,
backups, load, network, alerts, disk space, certificates and connected devices. The page never
opens by itself; a coloured dot on the sidebar item says when something needs a look.
From 0.5.1 the desktop shows alerts and connected devices as drawers below the other tiles.
**Connected devices** lists each signed-in PC (name, account, last contact, address, app
version) and can sign one out. [Server Updates](#optional-server-updates) is a separate,
optional drawer and does not require Prometheus. Alerts show only in Open ERP: nothing is emailed or sent
outside the shop.

Open ERP runs six of the checks itself. **Load** (CPU, memory, CPU temperature and server
uptime), **Network** (traffic and errors) and **Alerts** come
from a replaceable monitoring provider, chosen by `OPEN_ERP_MONITORING` in `api.env`
([ADR 0031](./adr/0031-replaceable-monitoring-provider.md)). Without one, those three
tiles say "Not set up". The first provider is [Prometheus](https://prometheus.io/), free
and self-hosted, with its node exporter. Both listen on `127.0.0.1` only, so no firewall
port opens and only programs on the server can read them.

1. Install them from Ubuntu and keep both on the server's own loopback address. In
   `/etc/default/prometheus`, set
   `ARGS="--web.listen-address=127.0.0.1:9090 --storage.tsdb.retention.time=30d"`.
   In `/etc/default/prometheus-node-exporter`, set `ARGS="--web.listen-address=127.0.0.1:9100"`.

   ```bash
   sudo apt install prometheus prometheus-node-exporter
   sudo nano /etc/default/prometheus
   sudo nano /etc/default/prometheus-node-exporter
   ```

2. Copy Open ERP's [Prometheus settings](../packaging/linux/prometheus.yml) and
   [alert rules](../packaging/linux/open-erp-alerts.yml), check them and restart:

   ```bash
   cd /opt/open-erp/code
   sudo install -m 644 packaging/linux/prometheus.yml /etc/prometheus/prometheus.yml
   sudo install -m 644 packaging/linux/open-erp-alerts.yml /etc/prometheus/open-erp-alerts.yml
   promtool check config /etc/prometheus/prometheus.yml
   sudo systemctl restart prometheus-node-exporter prometheus
   sudo ss -ltnp | grep -E ':(9090|9100)'
   ```

   `promtool` should report `SUCCESS` for both files. `ss` should list only
   `127.0.0.1:9090` and `127.0.0.1:9100`, never `0.0.0.0` or `*`.

3. Add `OPEN_ERP_MONITORING=prometheus` to `/etc/open-erp/api.env` (see
   [api.env.example](../packaging/linux/api.env.example)) and run
   `sudo systemctl restart open-erp-api`. Sign in as a setup administrator and open
   **Server Health**: Load should show CPU, memory and the CPU temperature, Network the
   traffic in and out, and Alerts "None firing." The temperature needs a sensor the node
   exporter can read (Intel's "Package id", AMD's "Tdie" or "Tctl"); a virtual machine
   usually has none, so Load leaves the temperature out.

**Settings.** `OPEN_ERP_PROMETHEUS_URL` (default `http://127.0.0.1:9090`) points at
Prometheus elsewhere. If [Cockpit](https://cockpit-project.org/) is installed, it already
uses port 9090: put Prometheus on `127.0.0.1:9091` and set this to `http://127.0.0.1:9091`.
A larger shop with one monitoring server watching several machines also sets
`OPEN_ERP_PROMETHEUS_INSTANCE` to this server's node exporter target (such as
`192.168.1.50:9100`) so only its readings and alerts show. A shop can install its own
provider instead: a Python package registered under the `open_erp.monitoring_providers`
entry-point group, named in `OPEN_ERP_MONITORING`.

**What each check means.** Disk space warns below 10% free and is a problem below 5%,
for the document and backup folders (and the database folder on SQLite). Certificates are checked the way a
desktop checks them and warn 60 days before either the server certificate or the shop
authority expires. Load needs a look at 90% CPU or memory or a CPU temperature of 85 °C,
and is a problem at 95 °C. CPU and network traffic are 5-minute averages. Network needs a
look after any network errors in the last hour, often a loose cable or a failing switch
port; virtual network cards (Tailscale, containers, VPNs) are left out so traffic is not
counted twice. A device counts as not
responding after 5 minutes without contact: the PC may be off or disconnected, and its
session stays until it expires or is signed out. If the provider cannot be reached, its
three tiles say "Unavailable" and the other six still work.

**To turn it off**, set `OPEN_ERP_MONITORING=none` (or remove the line) and restart the
API, then `sudo systemctl disable --now prometheus prometheus-node-exporter`.

## 15. Restart test

Check that everything comes back by itself after a restart. First sign out and close Open ERP on
the PCs; one left open shows "... did not answer within ... seconds" while the server restarts.

```bash
sudo reboot
```

After a minute or two, connect from a PC again (step 13). On the first install the API answered
again about a minute after the restart. On the server,
`systemctl status open-erp-api --no-pager` should say `active (running)`.

## Working from outside the shop (Tailscale)

Optional. The firewall (step 11) keeps the API on the shop network. People who work elsewhere
reach it through [Tailscale](https://tailscale.com): each of their PCs signs in to the shop's
Tailscale account and gets an encrypted connection to the server, with nothing opened on the
shop's router. The server offers its shop address over Tailscale, so remote PCs use the same
connection code, address and sign-in as PCs in the shop.

```text
Remote PC, signed in to Tailscale
    |   encrypted Tailscale connection
    v
Server: https://192.168.1.50:8443, the same address as in the shop
```

Tried on 2026-12-27 from a shop PC with Tailscale on, and from a remote tester's PC outside the
shop with the [access rules](#access-rules) below: Open ERP signed in on both, and the tester's PC
couldn't reach SSH. On 2026-12-28 another PC outside the shop added the server with a connection
code ([step 13](#13-connect-the-pcs)) and signed in. Not yet tried from a phone or after a server
restart.

**The account.** Sign up at <https://login.tailscale.com/start> with the company's email, and
turn on two-step sign-in for it. That account owns the shop's Tailscale network, and changing
it later is hard. Tailscale's free Personal plan is for non-commercial use, so the shop needs
Standard ($8 per person per month when checked on 2026-12-27; see
[pricing](https://tailscale.com/pricing)). Tailscale counts people, not devices: one seat covers
all of a person's PCs and phones. A person takes a seat when they first sign in, and the shop
pays for every seat it bought, even an empty one. The server is signed in with the company
account, so it shares the owner's seat. PCs in the shop don't need Tailscale.

**On the server:**

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --advertise-routes=192.168.1.50/32 --accept-dns=false
```

`tailscale up` prints a sign-in link: open it on a PC, sign in with the company account and
choose **Connect**. `--advertise-routes` offers only the server's own shop address (`/32`) over
Tailscale, and `--accept-dns=false` leaves the server's name lookups as they are. Two warnings
are expected: "IP forwarding is disabled" and "UDP GRO forwarding is suboptimally configured".
Both are about passing traffic on to other machines, and remote PCs only talk to the server
itself, so leave IP forwarding off. The install adds Tailscale's package source, so the monthly
`sudo apt full-upgrade` ([Updating Open ERP](#updating-open-erp)) updates it too.

**In the Tailscale admin console** (<https://login.tailscale.com/admin/machines>), open the
server's **...** menu:

1. **Edit subnet routes...**: tick the server's address and **Save**. The orange **Subnets**
   label turns blue.
2. **Disable key expiry**. Otherwise the server drops off Tailscale every 180 days until someone
   signs it in again. The row then shows **Expiry disabled**.

**On each remote PC:** install Tailscale from <https://tailscale.com/download/windows> and sign
in; Windows picks up the server's address by itself. Then connect as in step 13, with the same
connection code; checking the code needs Tailscale running. Tailscale asks each PC to sign in
again every 180 days (its default key expiry, which the server has turned off). To check the
path, in PowerShell:

```powershell
& "C:\Program Files\Tailscale\tailscale.exe" ping 192.168.1.50
```

It should answer `pong from ...`. A PC in the shop with Tailscale on uses it too, but the
connection still goes straight over the shop network (`via 192.168.1.50:41641`).

**The firewall doesn't cover Tailscale.** Tailscale adds its own rule ahead of ufw that lets in
everything arriving through it (`sudo iptables -S ts-input` shows
`-A ts-input -i tailscale0 -j ACCEPT`), so step 11's address range doesn't apply. Tailscale's
access rules do that job instead: set them before adding anyone but the owner.

### Access rules

Tailscale's starting rules let every device reach every other. Once they're replaced, being on
the shop's Tailscale network gives nobody access until a rule allows it. With the rules below:

- The owner and Tailscale admins reach every port on the server, including SSH.
- People listed in `group:open-erp-remote` reach Open ERP (port 8443) on the server's shop
  address only: not SSH, PostgreSQL or the server's Tailscale address.
- Everyone else reaches only their own devices.

Remote people's PCs and the owner's can't see each other: the owner's `tailscale status`
doesn't list a remote person's PC, while the server's does.

In the admin console, open **Access controls**, switch to the JSON editor, select everything and
replace it with:

```jsonc
{
  "groups": {
    "group:open-erp-remote": ["remote.person@example.com"]
  },
  "hosts": {
    "open-erp-server": "192.168.1.50",
    "open-erp-tailscale": "100.101.102.103"
  },
  "grants": [
    // Everyone can reach their own devices.
    {"src": ["autogroup:member"], "dst": ["autogroup:self"], "ip": ["*"]},
    // The owner and Tailscale admins can reach everything on the server.
    {"src": ["autogroup:owner", "autogroup:admin"], "dst": ["open-erp-server", "open-erp-tailscale"], "ip": ["*"]},
    // Remote Open ERP users reach Open ERP only.
    {"src": ["group:open-erp-remote"], "dst": ["open-erp-server"], "ip": ["tcp:8443"]}
  ],
  "tests": [
    {"src": "owner@example.com", "accept": ["open-erp-server:8443", "open-erp-server:22"]},
    {"src": "remote.person@example.com", "accept": ["open-erp-server:8443"], "deny": ["open-erp-server:22", "open-erp-tailscale:22", "open-erp-tailscale:8443"]}
  ]
}
```

Change `owner@example.com` to the company account, `remote.person@example.com` (twice) to the
remote person's email, `192.168.1.50` to the server's shop address and `100.101.102.103` to its
Tailscale address (the `100.x.x.x` shown for it under **Machines**). For more people, add their
emails to the group's list, and a test line each if you like. **Save** first runs the `tests`. If
the rules would lock the owner out or let a remote person reach SSH, it refuses and the old rules
stay. A test can name someone who hasn't joined yet. The starting rules also have a section for
Tailscale's own SSH feature; Open ERP doesn't use it, so leaving it out is fine.

**Adding a remote person:**

1. Add their email to `group:open-erp-remote` and save the rules.
2. Under **Users**, choose **Invite users** with the **Member** role.
3. Give them a server account (step 13). Check which document commands both versions support
   through the server (step 8). Skip commands that still use a folder on the PC.
4. Send them the connection code (step 13) by email or message. Checking it needs only port
   8443, which the access rules allow them; SSH stays closed. On their PC they install Tailscale
   and sign in with the invited email, install Open ERP and connect as in step 13.
5. **User approval** (**Settings > User management**; on by default for Tailscale networks made
   since 2025-05-22) holds a new person as **Needs approval** under **Users** until you choose
   **... > Approve**.
6. Check from their PC, in PowerShell:

   ```powershell
   Test-NetConnection 192.168.1.50 -Port 8443
   Test-NetConnection 192.168.1.50 -Port 22
   ```

   The first should say `TcpTestSucceeded : True`, the second a warning and
   `TcpTestSucceeded : False`.

## Trying it out first

For a first try, take a matching copy of the closed database and document tree. Once
the copy is verified, the shop can resume on the desktop. Use the server for testing
only. The two copies do not sync. Treat a training copy as private shop data.

**To keep the existing trial**, stage the next one in an empty database, a new private
document folder and a separate profile for the migration commands. Each import keeps
its source's workspace ID. Two databases can have the same document root ID but
different workspace IDs. Do not change the running service's selected database or
registered folder while staging. Its nightly job still backs up the original trial.
At the switch, check `OPEN_ERP_BACKUP_CONNECTION` against the selected connection and
`OPEN_ERP_MONITOR_WORKSPACE` (if enabled) against the selected database's workspace
ID, not its document root ID. Verify a fresh paired backup before relying on it.

**While the service uses a staged profile** (`APPDATA` in `api.env`), the API and paired
job read it and the new backup connection from `api.env`, and the new workspace ID from
`backup-status.env`. An interactive shell does **not** inherit these settings.
Before account, migration or export work, set the shell variable `profile` to the
exact `APPDATA` directory from the service's `api.env`. Check the selected database
and use the same prefix for subsequent Open ERP commands:

```bash
sudo -u openerp -H env APPDATA="${profile:?Set profile to the active APPDATA directory}" /opt/open-erp/venv/bin/python -m erp_api.server_database show
```

Stop if it shows the first trial instead of the active database. The setup screens
stop too: steps 5 to 8 and 10 say which database the API uses and offer no changes.
Restore drills must check the actual document path: for example, a root at
`/srv/open-erp/training/documents` restores under `training/documents` alongside
`backups`, not directly under `documents`. Keep the previous settings, database and
documents together for rollback, and once the staged copy has settled,
[make it the standard setup](#making-a-staged-copy-the-standard-setup).

**Training switch.** The training server ran this way from 2026-12-30 (the new paired
backup verified before the API restarted) until 2027-01-01, when its staged copy became
the standard setup.

**Only for a disposable trial**, after saving anything needed, the following commands
replace the old database instead. Do not run them to stage a second copy:

```bash
sudo systemctl stop open-erp-api
cd /tmp
sudo -u postgres dropdb open_erp
sudo -u postgres createdb --owner openerp open_erp
```

`dropdb` deletes the server's database, including everything entered on it during the trial.
Then repeat steps 6 and 7 with the newest file. If the documents changed, set the trial copy
aside and repeat step 8 into a new, empty folder:

```bash
sudo mv /srv/open-erp/documents /srv/open-erp/documents-trial
sudo mkdir /srv/open-erp/documents
sudo chown openerp:openerp /srv/open-erp/documents
sudo chmod 750 /srv/open-erp/documents
```

Start the API again with `sudo systemctl start open-erp-api`. The saved connection, the
certificates, the settings and the services stay as they are.

### Making a staged copy the standard setup

This guide's commands and the setup screens expect the standard places: the database
`open_erp`, documents in `/srv/open-erp/documents` and the `openerp` account's own profile.
These steps move a settled staged copy there and keep the first trial for rollback. The API
stops for about a minute, so first make sure nobody is signed in.

1. Take a paired backup:

   ```bash
   sudo systemctl start open-erp-backup
   journalctl -u open-erp-backup -n 5 --no-pager
   ```

   You should see `Verified local snapshot`. Stop here if you don't.
2. Save the current settings and stop the API:

   ```bash
   sudo install -d -m 700 /etc/open-erp/before-switch
   sudo cp -a /etc/open-erp/api.env /etc/systemd/system/open-erp-backup.service.d/workspace-backup.conf /etc/open-erp/before-switch/
   sudo systemctl stop open-erp-api
   ```

3. Rename both databases. Change `open_erp_staged` to the staged database's name (the
   `server_database show` command above, with the `APPDATA` prefix, shows it). If PostgreSQL
   refuses either rename, neither happens:

   ```bash
   cd /tmp
   sudo -u postgres psql -v ON_ERROR_STOP=1 -1 -c "ALTER DATABASE open_erp RENAME TO open_erp_first_trial" -c "ALTER DATABASE open_erp_staged RENAME TO open_erp"
   ```

4. Swap the document folders. Change `/srv/open-erp/staged/documents` to the staged folder
   (named in `document_roots.json` in the staged profile's `Open ERP` folder):

   ```bash
   sudo mv /srv/open-erp/documents /srv/open-erp/documents-first-trial
   sudo mv /srv/open-erp/staged/documents /srv/open-erp/documents
   sudo chmod 750 /srv/open-erp/documents
   ```

   Both trials share a document root ID, so the standard profile already points that ID at
   `/srv/open-erp/documents`.
5. Show the standard connection, then edit `api.env`:

   ```bash
   sudo -u openerp -H /opt/open-erp/venv/bin/python -m erp_api.server_database show
   sudo nano /etc/open-erp/api.env
   ```

   Delete the `APPDATA` line and set `OPEN_ERP_BACKUP_CONNECTION` to the ID at the end of the
   line marked `*` (it starts with `postgresql:`). Leave `OPEN_ERP_MONITOR_WORKSPACE` in
   `backup-status.env` as it is: the workspace ID moved with the database.
6. If the backup drop-in was changed by hand, put back the release's copy:

   ```bash
   sudo install -m 644 /opt/open-erp/code/packaging/linux/workspace-backup.conf /etc/systemd/system/open-erp-backup.service.d/workspace-backup.conf
   sudo systemctl daemon-reload
   ```

7. Start the API and take another paired backup:

   ```bash
   sudo systemctl start open-erp-api
   sudo systemctl start open-erp-backup
   journalctl -u open-erp-backup -n 5 --no-pager
   ```

   You should see `Verified local snapshot` again.

To undo, stop the API and reverse steps 3 to 6 with the copies in `/etc/open-erp/before-switch`.
After a week of verified nightly backups, delete the first trial
(`sudo -u postgres dropdb open_erp_first_trial` and `sudo rm -r /srv/open-erp/documents-first-trial`)
and the staged folder's leftover profile.

## Updating Open ERP

Check the release notes for required server features and API contracts. Update the server
first when a desktop needs a new server capability. Do **not** update Linux just to match
the Windows number. GitHub's **Latest** badge stays on 0.5.3 for 0.6.0 and 0.6.1, so a 0.5.3
server reports 0.5.3 as current and a 0.6.1 server reports 0.6.1 as current.
On a 0.5.3 desktop choose **Check for Updates...** before sign-in or in a server workspace.
The old local workspace Help check follows GitHub's **Latest** badge, not the Windows list.

From 0.4.9, the server and the desktops check compatibility at sign-in by API contract
number. For example, 0.4.9 and 0.4.10 both use contract 1; 0.5.0 uses contract 2, so a
0.5.0 server refuses 0.4.x desktops and a 0.5.0 desktop asks a 0.4.x server to be updated.
Update the server first so IT-only sign-ins can read the shop's idle timeout. On a
0.4.9 server the 0.4.10 desktop warns and locks those sessions after five idle minutes.

- **A desktop with a contract too old for the server** is refused and offered the update.
- **An update with a contract too new for the server** is held. If it is already installed,
  the server refuses sign-in and the desktop offers the newest release that matches the server
  (Setup replaces the program files; settings, saved servers and drafts stay). Save or finish
  work first, and don't open local workspaces that the newer version already upgraded.
- **Setup administrators** see a **Newer Open ERP Desktops** message at sign-in, after the
  backup check: which newer versions were turned away, who tried and when. The server notes a
  try only after the right password. **Plan Update** closes the message until the next
  sign-in; **Skip This Version** hides that version and older ones for every administrator
  (History records who skipped it). A later version shows a new message, and updating the
  server clears it.

The Qt chooser can also check for a published **Windows** installer without opening a
workspace. Select the private server and choose **Check for Updates...**. Without a
confirmed server version it offers only releases with the desktop's current contract.
This does not update Linux or pull changes into a development checkout.

### Manual server update

Use this procedure to move to 0.5.3, the first release containing
[Server Updates](#optional-server-updates), and whenever that tool requires a manual
update. **0.5.2 cannot install the updater itself.**
Arrange downtime and check that the backup succeeded before proceeding.
Use only the intended server tag below. Do not substitute a Windows-only release:

```bash
sudo systemctl start open-erp-backup
sudo systemctl stop open-erp-api
cd /opt/open-erp/code
sudo git fetch --tags
sudo git checkout v0.5.3
sudo /opt/open-erp/venv/bin/pip install -c packaging/linux/server-constraints.txt setuptools
sudo /opt/open-erp/venv/bin/pip install --no-build-isolation -r packaging/linux/server-requirements.txt
sudo cp packaging/linux/open-erp-api.service packaging/linux/open-erp-backup.service packaging/linux/open-erp-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start open-erp-api
```

The first line makes a backup before anything changes.

**Adding the setup screens (0.5.3 to 0.6.1, optional).** Run the same commands with
`v0.6.1` in the checkout line; nothing else on the server changes. Then install the screens
with `sudo python3 packaging/linux/open-erp-setup.py`. They check what is already done and
ask before changing anything. Then check whether the new
server version added settings:
`sudo diff packaging/linux/api.env.example /etc/open-erp/api.env` shows the differences. Your
three changed values are expected; add anything else to your `api.env` and restart the API
(`sudo systemctl restart open-erp-api`).

If you installed [Prometheus](#server-health-and-prometheus), copy the new version's alert
rules too, check them and reload (0.5.1 added CPU temperature and network error alerts, and
0.5.2 fixed the network error rule):

```bash
sudo install -m 644 packaging/linux/open-erp-alerts.yml /etc/prometheus/open-erp-alerts.yml
promtool check config /etc/prometheus/prometheus.yml
sudo systemctl reload prometheus
```

If using paired backups, compare the installed drop-in with `packaging/linux/workspace-backup.conf`
and keep the selected repository path. Recheck step 14 after the upgrade. Do not switch to
a release without the backup helper while the drop-in is installed.

**Training server (2026-12-30):** the upgrade from `c4182c8` to `v0.4.9` verified a paired
backup before and after the change. After checking that the updated venv ran
`python -m qms_common.workspace_backup --help` without the temporary `PYTHONPATH`, the
operator removed that setting from `workspace-backup.conf` and switched its helper commands
to `packaging/linux/backup-api.sh`. The repository, credential and site protections stayed
in place. The service no longer uses `/opt/open-erp/training-backup`. Checked HTTPS and
the nightly timer passed; check the next scheduled run's journal as well. Do not repeat
`restic init`.

For Ubuntu and PostgreSQL updates, run `sudo apt update` and `sudo apt full-upgrade -y` about
once a month, outside working hours. Ubuntu installs its own security updates by itself, but
not PostgreSQL's.

### Optional Server Updates

This lets a **setup administrator** approve a published, compatible Open ERP server
update from Qt. It is not unattended patching. Rehearse on a disposable Linux installation
first, with a tested restore and another way to reach the server if the API does not start.

**One-time Linux setup.** Manually install a release containing the updater on the server
and a desktop with the new drawer. Use the kit's root-owned Git checkout, editable Python
installation, working shop HTTPS certificate and [paired Restic backup](#optional-local-restic-backup).
Set up [Backup Status](#optional-backup-status-and-retry) for the same PostgreSQL workspace
and verify a monitored run. The `workspace-backup.conf` and `backup-status.conf` drop-ins
are required; backup Retry, off-site copy and Prometheus are not. The server needs outbound
HTTPS access to GitHub for release metadata, the contract label and the source tag.

Outside working hours, confirm the current tag is the installed release, the status is
clean and there are no pending requests. Stop if any check fails. Keep the
[helper](../packaging/linux/update-server.py) outside the checkout, owned by root:

```bash
cd /opt/open-erp/code
sudo git describe --tags --exact-match HEAD
sudo git status --short
sudo test ! -e /run/open-erp-retry/open-erp-update
sudo test ! -e /run/open-erp-retry/preparing-update
sudo install -D -o root -g root -m 644 packaging/linux/update-server.py /usr/local/libexec/open-erp-update.py
sudo install -m 644 packaging/linux/open-erp-update.service packaging/linux/open-erp-retry@.path /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now open-erp-retry@update.path
systemctl is-active open-erp-retry@update.path
```

Enable only the watcher. It starts the [one-shot service](../packaging/linux/open-erp-update.service)
on request; do not start the service by hand or give the API account sudo access.
The API and desktop cannot supply a command or repository. If the kit changes later,
review and reinstall the helper and units manually, preserving site settings.

**Check and install.**

1. Open **IT & Systems > Server Health > Server Updates > Check for Updates**.
   Refresh alone reads the last result. Checking can fetch a Git tag but does not switch
   the running code or interrupt anyone.
2. Review the installed and published server versions. The 0.5.3 helper reads the release
   marked **Latest** in Downloads, not the newest Windows installer. It requires Setup,
   source zip, checksums and one two-line [contract label](../packaging/README.md#publishing-the-source-agpl-30)
   pinning the exact development-repository commit. The tag must match that pin, advance
   from the installed revision and keep both desktop contract limits. Changes under
   `packaging/linux` (including services or alert rules) or to any `pyproject.toml` require
   a [manual update](#manual-server-update). No branch, downgrade or dependency install is offered.
3. Choose a quiet period away from scheduled backups. Stop any other writers. Have everyone
   save and sign out, including your other sessions. Check **Connected devices** and
   **Refresh**. Within 30 minutes of the check, choose **Install &lt;version&gt;...** and confirm.
   The server checks again for other sessions, pauses new sign-ins and signs you out.
   The desktop closes when the request is queued. **That is not confirmation of installation.**
4. The independent service rechecks the release, stops the API and runs the paired job.
   Unlike an ordinary backup the API stays stopped through verification. Only a fresh
   verified database-and-documents backup allows the switch. The service restarts the
   API and checks HTTPS and both compatibility numbers. Sign back in and check the
   **last result**, version and Backup Status. Update Windows desktops separately.

**Failure or interruption.** If the check expired, check again. If disconnected during
approval, inspect the last result before retrying. If the API stays down, use the server:

```bash
sudo systemctl --no-pager status open-erp-retry@update.path open-erp-update open-erp-backup open-erp-api
sudo journalctl -u open-erp-update -u open-erp-backup -u open-erp-api -n 100 --no-pager
sudo cat /var/lib/open-erp-update/status.json
sudo git -C /opt/open-erp/code status --short
sudo git -C /opt/open-erp/code rev-parse HEAD
```

The status file appears after the first result. A failed backup prevents the switch;
the helper tries to restart a known clean checkout. Check the journal, actual commit
and verified snapshot ID before starting a stopped API. **Do not blindly switch back:**
new code may already have upgraded the database. Keep users out, preserve the files and
use the [paired restore drill](#optional-local-restic-backup) on an isolated host with
matching code if recovery is necessary. Rehearse a refused install with another user,
a failed backup, a successful restart and a failed restart before shop use.

To turn off desktop requests, wait for pending work to finish, then run
`sudo systemctl disable --now open-erp-retry@update.path` before removing backup monitoring.
This leaves scheduled backups and the other watchers alone.

## Troubleshooting

| What you see | What it means |
| --- | --- |
| The Ubuntu installer finds no wired network connection | The standard kernel has no driver for the network ports. Restart from the USB stick and choose **Ubuntu Server with the HWE kernel** (step 1). |
| `dpkg -l ubuntu-server` lists nothing, or common commands are missing | The minimized version was installed. Run `sudo unminimize`, then `sudo apt install -y ubuntu-server` (step 1). |
| `systemctl status open-erp-api` says `failed` or `activating (auto-restart)` | Read `journalctl -u open-erp-api -n 100 --no-pager`; the rows below cover the usual causes. |
| `cannot assign requested address` in the API log | The server's address isn't the one in `/etc/open-erp/api.env`. Check `hostname -I` and the Deco reservation. |
| `address already in use` in the API log | Another program uses port 8443. |
| A missing file in `/etc/open-erp/tls` in the API log | Run the certificate script (step 9). |
| On a PC: "The server's HTTPS certificate could not be verified ..." | The PC doesn't recognize the shop's certificate yet: add the server with its connection code (step 13), or trust the certificate by hand (step 9). Or the URL's address isn't the certificate's. |
| On a PC, checking a connection code: "The server's certificate doesn't match the connection code." | The code was cut short or changed, it is for another server, or the shop's certificate authority was made again. Send the code again from **Server Access > Connection Code**. If it still fails, don't sign in from that PC: something else may be answering at the server's address. |
| On a PC, checking a connection code: "Can't reach the server at ..." | Outside the shop, Tailscale isn't running or signed in (see the Tailscale row below). In the shop, check the PC's network, the firewall's range (step 11) and that the API runs (`systemctl status open-erp-api`). |
| On a PC: "The server at ... can't hand out its certificate yet." or "This server can't make connection codes yet." | The server runs an Open ERP from before connection codes. Update it ([Updating Open ERP](#updating-open-erp)), or trust the certificate by hand meanwhile (step 9). |
| On a PC: "The server at ... isn't set up to hand out its certificate.", or Server Access says "The server can't hand out its certificate authority." | The API can't read `/etc/open-erp/tls/shop-ca.crt`, or the file `OPEN_ERP_CA_CERTIFICATE` names in `api.env`. The API log says why (`Could not hand out the certificate authority in ...`). Run the certificate script again (step 9); it puts the file back. |
| On a PC, checking a connection code: "The server's certificate isn't made for the address ..." | The code's address isn't the certificate's, for example after the server's address changed. Run the certificate script for the new address (step 9) and send the new code. |
| On a PC, checking a connection code: "The server's certificate isn't valid today." | Check the PC's date. If it is right, the server certificate ran out: renew it (step 9). |
| On a PC: `scp` keeps answering "Please type 'yes', 'no' or the fingerprint:" | Type the whole word `yes` (step 9). |
| On a PC: `certutil` says "Administrator permissions are needed" and `0x80070005 (WIN32: 5 ERROR_ACCESS_DENIED)` | The window isn't running as administrator. Open PowerShell with **Run as administrator**; its title bar starts with **Administrator:** (step 9). |
| On a PC: `curl.exe` says `SEC_E_WRONG_PRINCIPAL`, or `Invoke-WebRequest` says "Could not establish trust relationship for the SSL/TLS secure channel." | Windows' own HTTPS check refuses the server's certificate ([known limits](#known-limits)). Check the connection with Open ERP instead (step 13). |
| On a PC: "... did not answer within ... seconds" | The address is wrong, or the firewall's range doesn't include the PC (step 11). |
| On a PC outside the shop, Open ERP can't reach the server | Tailscale isn't running or signed in on the PC, or the server's route isn't approved (its **Subnets** label is orange in the admin console). `tailscale ping` should answer ([Working from outside the shop](#working-from-outside-the-shop-tailscale)). For a remote person, also check that **Users** doesn't show them as **Needs approval** and that their email is in `group:open-erp-remote` ([Access rules](#access-rules)). |
| On a PC: "... is not running or refused the connection" | The API is stopped: `sudo systemctl start open-erp-api`. |
| On a PC: "The Open ERP API returned an error (400).", or "The server doesn't answer to the address ..." while checking a connection code; `curl` says `Invalid host header` | The URL's (or code's) address isn't `OPEN_ERP_PILOT_HOST` in `api.env`. |
| "Peer sign-in needs a PostgreSQL login named after this Linux account" | The command ran as your own login. Put `sudo -u openerp -H` in front of it. |
| "This copy of shop.sqlite3 is older than work saved on ..." | Google Drive hadn't finished syncing. Let it finish, then copy both files again (step 6). |
| "The PostgreSQL database already holds Open ERP records or server accounts" | The database isn't empty. To start over, see [Trying it out first](#trying-it-out-first). |
| "An account already exists; first-administrator setup is no longer available." | There is an administrator already. Use `auth_admin --recover` to set its password. |
| "Could not configure the server document folder: ... is not marked as an Open ERP document folder." | The workspace has a document folder, and the server's folder lacks its hidden `.open-erp-root` file. Copy the folder, or just that file (step 8). |
| On a PC, records show your username instead of your name | Your server account isn't linked to your employee number (step 7). |
| On a PC, a file list says "Job Documents are unavailable: Not Found" (or Manufacturing Drawings, Customer Documents, Employee Files) | The server runs an older Open ERP than the PC, without the file service. Update the server ([Updating Open ERP](#updating-open-erp)). |
| `fatal: detected dubious ownership in repository` | Use `sudo git`. |
| "The specified PostgreSQL connection is not saved for this OS account." in the backup log | `OPEN_ERP_BACKUP_CONNECTION` in `api.env` doesn't match what `server_database show` lists (step 5). |

## Known limits

- **Training only.** The second import verified current files, folder tags, Sales and
  certificate hashes. It is active for testing only; the desktop remains authoritative.
- **Connection codes are new.** On 2026-12-28 one PC outside the shop added the shop's server
  with a code over Tailscale and signed in, and the 0.4.8 release build passed the same four
  steps; no PC in the shop has used one yet. PCs need Open ERP 0.4.8 or newer for the button;
  the by-hand way (step 9) still works.
- **Windows' own HTTPS tools refuse the server's certificate.** `curl.exe` and PowerShell's
  `Invoke-WebRequest` reject it even on a PC that trusts the shop's certificate authority, while
  Open ERP and `curl` on the server accept it. Web browsers weren't tried. Check the server with
  Open ERP (step 13).
- **Some document actions still use a folder on the PC.** Check step 8 and the installed
  versions before working with a trial copy.
- **Always start with a move** (step 6): a server started on an empty database doesn't create
  every table yet.
- **One address only.** The API answers on the server's shop address only. PCs outside the shop
  reach that address through Tailscale
  ([Working from outside the shop](#working-from-outside-the-shop-tailscale)); the server's own
  Tailscale address (`100.x.x.x`) and a server name don't work yet.
- **Retirement is a separate step.** After verification, [retire the original desktop
  copy](./postgresql-server.md#retire-the-original-desktop-copy), wait for every PC to sync and
  make the old Drive tree read-only. Old builds do not understand the retirement markers.
- **Nightly backups are database-only by default.** The optional paired job in step 14
  passed a small training rehearsal, but is local only and still needs a full recovery drill.
- **The version check needs 0.4.9 or newer on both sides** (see [Updating Open ERP](#updating-open-erp)).
