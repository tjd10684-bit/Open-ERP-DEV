# Installing the Open ERP server on Linux

> **Status: tried once, with a copy of the shop's workspace.** On 2026-12-25 all 15 steps ran on
> the [reference server](./shop-server-hardware.md) (Ubuntu 24.04.5) with a training copy of the
> workspace and without copying the documents. This guide includes the corrections that install
> found. The files in [`packaging/linux`](../packaging/linux) are also checked by automated tests
> on Windows and against a simulated Ubuntu 24.04 install. The shop hasn't switched over yet.
> Try it first with a **copy** of the shop's workspace while the shop keeps working as usual
> ([Trying it out first](#trying-it-out-first)), and read the [known limits](#known-limits)
> before switching the shop over.

This guide sets up the shop server: Ubuntu Server 24.04 LTS, PostgreSQL 17 and the Open ERP API
that the desktop app connects to. It assumes no Linux experience; every command is given in full.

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

## Before you start

- The server is assembled and passed the
  [first power-on checks](./shop-server-hardware.md#first-power-on-checks).
- A USB stick of 4 GB or more for the Ubuntu installer, and a Windows PC on the shop network.
- **The same Open ERP version as the desktops.** Install the same version on the server and
  the PCs, and update them together: they don't check each other's version yet, so a mismatch
  can fail in confusing ways. Version 0.4.4 and older don't include the server files. A PC
  that runs Open ERP from the source code needs the server on the same commit instead (step 4).
- About two hours.

**Reading the commands.** Type or paste each command on its own line. Replace:

- `192.168.1.50` with your server's address (step 1 shows how to find it). It is only an
  example; Deco networks use addresses such as `192.168.68.50`.
- `you` with the Linux login you create in step 1.

Commands that start with `sudo` run as the administrator. The first one asks for your
password; nothing shows while you type it. The "you should see" blocks are examples: dates,
IDs and numbers will differ.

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

The repository is public, so no GitHub login is needed. The last command lists the newest
versions, newest first. Switch to the desktops' version, for example:

```bash
sudo git checkout v0.4.8
ls packaging/linux
```

Git says you are in a "detached HEAD" state. That is normal: it means "exactly this version".
`ls` must list the server files (`server-requirements.txt` and others); "No such file or
directory" means that version is too old for this guide. Use `sudo` for every `git` command
here: the code belongs to the administrator, and git refuses to work on it otherwise
("dubious ownership").

If a PC runs Open ERP from the source code rather than the installer, use its commit instead of
a version name: `git log -1 --format=%h` in that PC's code folder shows it, for example
`61e366f`, and `sudo git checkout 61e366f` switches the server to it. Version 0.4.6 is the
first with the document service, and 0.4.8 the first with connection codes (step 9).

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
Next: keep the SQLite file as a backup, start the API, create the first server account,
then check the records on the server before the shop stops using the desktop copy.
```

Keep `/var/lib/open-erp/shop.sqlite3` until you are sure the server's copy is good.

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

Being a setup administrator *and* having the Admin role is what lets this account add everyone
else from a PC in step 13.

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

You can also link it later from a PC: **Database > Server Accounts...**, select the account,
**Link Employee...**, then sign out of Open ERP and back in. The `--role` option also changes an
existing account's role (`--role shop_floor`, `--role office` or `--role none`), and
`--recover` resets a forgotten administrator password.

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
document folder, the copy brings it along; that does no harm. Delete your copy afterwards with
`rm -r ~/documents-copy`.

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

> **How the PCs reach this folder.** The PCs never open this folder directly. The API hands out
> its files by each person's role and records every change. So far that covers the four record
> file lists: Part Builder's drawings, PO Builder's customer documents, Job Builder's job
> documents and Employee Registry's files. **Open** downloads a private copy to the PC, and
> **Send Back Changes** returns an edited copy. Removed files stay in the folder's hidden
> `.open-erp-recycle` area for 90 days. The server also makes and files the documents Open ERP
> prints: quotes, cut sheets, tool build sheets, invoices, packing labels, travelers and
> document packets. Every other document action (certificates, finance files, the inbox, the
> Shop Board card's documents, Quality's reports and the rest) still uses a folder on the PC,
> such as the Google Drive one, which Open ERP finds by the same hidden file. That is also true
> while you try the server out: those actions save into the shop's real folder.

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
stays as it is. Once the server runs, **Database > Server Accounts... > Connection Code...**
shows the same code again.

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
curl --cacert /etc/open-erp/tls/shop-ca.crt https://192.168.1.50:8443/health
```

The answer `{"detail":"Missing or invalid API credential."}` means it works: the API answered
over checked HTTPS and refused only because `curl` didn't sign in.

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

Then add everyone else from this PC: **Database > Server Accounts... > New Account...**. Give
each person a username, a password of 12 or more characters (tell them yourself), a role and,
for Time Tracker, their employee. The window asks for your own password whenever you give a
role. **Signed In Now** and **History** on the same window show who is connected and what
changed.

Each person then connects their PC the same way, with the code and their own username and
password. **Connection Code...** on the Server Accounts window shows the code to send them,
after checking it the way their PC will. Send it yourself, by email or message, so they know it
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
- **Documents aren't in the nightly backup.** Back up `/srv/open-erp/documents` separately.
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
3. Give them a server account (step 13). Document commands other than the record file lists use
   a folder on their own PC ([known limits](#known-limits)), so they should skip those.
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

For a first try, use a copy of the workspace while the shop keeps working in the desktop copy as
usual, and use the server for testing only. When you are ready to switch for real, or want to
try again with fresher data, start over with the newest file:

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

## Updating Open ERP

Update the server and the desktops together, to the same version, server first: an updated
PC expects the newer server's features (its file lists say "... are unavailable: Not Found" on an
older server). The 0.4.5 desktop can sign in to a 0.4.6 server but still looks for job documents
on the PC; the server's file lists need 0.4.6 or newer on the desktops too. Replace `v0.4.8`
below with the desktops' version (or commit) before updating:

```bash
sudo systemctl start open-erp-backup
sudo systemctl stop open-erp-api
cd /opt/open-erp/code
sudo git fetch --tags
sudo git checkout v0.4.8
sudo /opt/open-erp/venv/bin/pip install -c packaging/linux/server-constraints.txt setuptools
sudo /opt/open-erp/venv/bin/pip install --no-build-isolation -r packaging/linux/server-requirements.txt
sudo cp packaging/linux/open-erp-api.service packaging/linux/open-erp-backup.service packaging/linux/open-erp-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start open-erp-api
```

The first line makes a backup before anything changes; use the new version's name in
`checkout` (or the commit, for PCs that run from the source code; see step 4). Then check
whether the new version added settings:
`sudo diff packaging/linux/api.env.example /etc/open-erp/api.env` shows the differences. Your
three changed values are expected; add anything else to your `api.env` and restart the API
(`sudo systemctl restart open-erp-api`).

For Ubuntu and PostgreSQL updates, run `sudo apt update` and `sudo apt full-upgrade -y` about
once a month, outside working hours. Ubuntu installs its own security updates by itself, but
not PostgreSQL's.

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
| On a PC, checking a connection code: "The server's certificate doesn't match the connection code." | The code was cut short or changed, it is for another server, or the shop's certificate authority was made again. Send the code again from **Server Accounts... > Connection Code...**. If it still fails, don't sign in from that PC: something else may be answering at the server's address. |
| On a PC, checking a connection code: "Can't reach the server at ..." | Outside the shop, Tailscale isn't running or signed in (see the Tailscale row below). In the shop, check the PC's network, the firewall's range (step 11) and that the API runs (`systemctl status open-erp-api`). |
| On a PC: "The server at ... can't hand out its certificate yet." or "This server can't make connection codes yet." | The server runs an Open ERP from before connection codes. Update it ([Updating Open ERP](#updating-open-erp)), or trust the certificate by hand meanwhile (step 9). |
| On a PC: "The server at ... isn't set up to hand out its certificate.", or Server Accounts says "The server can't hand out its certificate authority." | The API can't read `/etc/open-erp/tls/shop-ca.crt`, or the file `OPEN_ERP_CA_CERTIFICATE` names in `api.env`. The API log says why (`Could not hand out the certificate authority in ...`). Run the certificate script again (step 9); it puts the file back. |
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

- **Tried once, with a training copy.** The first install used a copy of the workspace and
  didn't copy the documents; the shop hasn't switched over yet. See the top of this guide.
- **Connection codes are new.** On 2026-12-28 one PC outside the shop added the shop's server
  with a code over Tailscale and signed in, and the 0.4.8 release build passed the same four
  steps; no PC in the shop has used one yet. PCs need Open ERP 0.4.8 or newer for the button;
  the by-hand way (step 9) still works.
- **Windows' own HTTPS tools refuse the server's certificate.** `curl.exe` and PowerShell's
  `Invoke-WebRequest` reject it even on a PC that trusts the shop's certificate authority, while
  Open ERP and `curl` on the server accept it. Web browsers weren't tried. Check the server with
  Open ERP (step 13).
- **Only the record file lists and generated documents use the server's document folder**
  (step 8); every other document action still uses a folder on the PC.
- **Always start with a move** (step 6): a server started on an empty database doesn't create
  every table yet.
- **One address only.** The API answers on the server's shop address only. PCs outside the shop
  reach that address through Tailscale
  ([Working from outside the shop](#working-from-outside-the-shop-tailscale)); the server's own
  Tailscale address (`100.x.x.x`) and a server name don't work yet.
- **The desktop copy isn't locked after the switch.** Nothing stops a PC from opening the old
  Google Drive workspace; work entered there never reaches the server. Remove it from each PC's
  workspace list (right-click it in the workspace chooser) once the shop uses the server.
- **Nightly backups cover the database only**, not the documents (step 14).
- **No version check between the server and the desktops** (see [Before you start](#before-you-start)).
